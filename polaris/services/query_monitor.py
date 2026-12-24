"""Review query-informed storage proposals and apply one explicitly approved snapshot."""

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path

from polaris.config import get_settings
from polaris.services.acquisition import proposal_for, run_records
from storage.catalog import stable_128_bit_id
from storage.hierarchy import HierarchyLevel
from storage.ingest_data.downloaded_manifest import _write_jsonl_atomically
from storage.ingest_data.get_remote_data.get_remote_data import describe_requests, merge_policies
from storage.ingest_data.incremental import support_index
from storage.ingest_data.ingest_data import _ingestion_lock, validate_existing_store
from storage.ingest_data.product_partitions import _read_jsonl, dataset_variant_identity
from storage.ingest_data.publication import staged_store, store_snapshot
from storage.limits import storage_budget, storage_bytes
from storage.query_data.query_data import _plan


def _key(row):
    return (row["dataset_variant_id"], row["variable"],
            row["temporal_resolution"], row["coarseness_factor"])


def _demand(settings, now):
    """Score every logged request by age, including unmet demand and repeated requests."""
    half_life = settings.access["half_life_days"]
    scores = Counter()
    proposals = {}
    ignored = 0
    entries = _read_jsonl(settings.query_log)
    for entry in entries:
        try:
            age = (now - datetime.fromisoformat(entry["submitted_at"])).total_seconds()
            weight = 2 ** (-max(age, 0) / (86400 * half_life))
            plan = _plan(entry["query"], settings)
        except (ValueError, KeyError, TypeError):
            ignored += 1
            continue
        used = {
            _key(g.group.blocks[ref.block])
            for g in plan.coverage.groups for s in g.layout.selections for ref in s.inputs
        }
        for key in used:
            scores[key] += weight
        proposal = proposal_for(plan, settings, for_monitor=True)
        if proposal and proposal["records"]:
            item = proposals.setdefault(proposal["id"], dict(proposal, score=0.0))
            item["score"] += weight
    return scores, proposals.values(), len(entries), ignored


def propose(settings, *, now=None):
    """Rank whole retention levels and missing requests without changing the store."""
    now = now or datetime.now(timezone.utc)
    config = deepcopy(settings.access)
    if not math.isfinite(config["half_life_days"]) or config["half_life_days"] <= 0:
        raise ValueError("Query half-life must be positive")
    with store_snapshot(settings):
        budget = storage_budget(settings)
        scores, candidates, count, ignored = _demand(settings, now)
        rows = _read_jsonl(settings.product_index)
        support = _read_jsonl(support_index(settings))
        catalog = _read_jsonl(settings.datasets_catalog)
        variants = {entry["dataset_variant_id"]: entry for entry in catalog}
        combined = {r["series_id"] for r in support if r.get("combined")}
        groups = defaultdict(list)
        for row in rows:
            groups[_key(row)].append(row)
        levels = []
        for key, items in sorted(groups.items()):
            variant, variable, unit, factor = key
            source = variants[variant]
            # Carry the registered year restriction through retirement and approval.
            level = HierarchyLevel(unit, factor).to_dict()
            policy = source["variables"][variable]["levels"]
            retained = next((v for v in policy if v["space"] == level["space"]
                             and v["time"] == level["time"]), level)
            levels.append(dict(
                variant=variant, variable=variable,
                repository=source["repository"], dataset=source["dataset"],
                additional_parameters=source["additional_parameters"],
                first_label=min(r["time_start"] for r in items),
                last_label=max(r["time_end"] for r in items),
                level=retained, score=scores[key],
                partitions=[r["partition_id"] for r in items],
                bytes=sum((settings.products_dir.parent / r["relative_path"]).stat().st_size
                          for r in items),
                protected=any(r["series_id"] in combined for r in items),
            ))
        snapshot = stable_128_bit_id([rows, support, catalog])
    remaining = Counter(key[:2] for key in groups)
    keep, remove = [], []
    projected = budget.current_data_bytes
    for level in sorted(levels, key=lambda item: (item["score"], -item["bytes"])):
        pair = level["variant"], level["variable"]
        if projected > budget.storage_limit_bytes and remaining[pair] > 1 and not level["protected"]:
            projected -= level["bytes"]
            remaining[pair] -= 1
            remove.append(level)
        else:
            keep.append(level)
    removed = {(item["variant"], item["variable"]) for item in remove}
    # Approved removals run first. Recheck the actual store in retrieve_requests.
    batch = storage_budget(settings, used=projected) if remove else budget
    downloads, deferred = [], []
    records, requests = [], []
    reserved = 0
    after_removals = projected
    for item in sorted(candidates, key=lambda c: -c["score"]):
        # Do not re-add a level during the same approved transaction.
        conflicts = any((dataset_variant_identity(r)[0], settings.name_docs[r["repository"]]
                         [r["dataset"]]["variables"][r["variable"]]) in removed
                        for r in item["records"])
        if conflicts:
            deferred.append(item)
            continue
        # Reprice the physical files and union of retention levels as one batch.
        proposed = merge_policies(records + item["records"], settings)
        files = describe_requests(proposed, settings)
        transfer = sum(r["download_bytes"] for r in files)
        storage = after_removals + sum(r["storage_bytes"] for r in files)
        if transfer > batch.download_limit_bytes or storage > batch.storage_limit_bytes:
            deferred.append(item)
            continue
        downloads.append(item)
        records, requests = proposed, files
        projected, reserved = storage, transfer
    result = dict(
        as_of=now.isoformat(), snapshot=snapshot, queries=count, ignored=ignored,
        config=config, limits=asdict(batch), storage_bytes=budget.current_data_bytes,
        projected_bytes=projected, projected_transfer_bytes=reserved,
        retain=keep, remove=remove, download=downloads, deferred=deferred,
        records=records, requests=requests,
        executable=projected <= batch.storage_limit_bytes and reserved <= batch.download_limit_bytes,
    )
    result["id"] = stable_128_bit_id(result)
    return result


def _retire(levels, settings):
    """Remove only selected product files and retire their policy, preserving all support."""
    ids = {pid for level in levels for pid in level["partitions"]}
    retired = defaultdict(list)
    for level in levels:
        retired[level["variant"], level["variable"]].append(level["level"])
    with staged_store(settings) as staged:
        catalog = _read_jsonl(staged.datasets_catalog)
        for entry in catalog:
            for variable, policy in entry["variables"].items():
                drop = retired.get((entry["dataset_variant_id"], variable), ())
                policy["levels"] = [level for level in policy["levels"] if level not in drop]
                if not policy["levels"]:
                    raise ValueError("Cannot remove the last managed level")
        support = _read_jsonl(support_index(staged))
        for row in support:
            drop = retired.get((dataset_variant_identity(row)[0], row["variable"]), ())
            row["levels"] = [level for level in row["levels"] if level not in drop]
        keep = []
        for row in _read_jsonl(staged.product_index):
            if row["partition_id"] in ids:
                (staged.products_dir.parent / row["relative_path"]).unlink()
            else:
                keep.append(row)
        _write_jsonl_atomically(staged.product_index, keep)
        _write_jsonl_atomically(staged.datasets_catalog, catalog)
        _write_jsonl_atomically(support_index(staged), support)
        validate_existing_store(staged)


def apply_plan(plan, approval_id, settings):
    """Recompute the approved actions under the ingestion lock and reject drift."""
    if not approval_id or approval_id != plan.get("id"):
        raise ValueError("Explicit approval of this proposal ID is required")
    with _ingestion_lock(settings):
        current = propose(settings, now=datetime.fromisoformat(plan["as_of"]))
        if current != plan:
            raise ValueError("Storage, workload or limits changed. Review a new proposal.")
        if not current["executable"]:
            raise ValueError("Insufficient storage or download allowance")
        validate_existing_store(settings)
        if current["remove"]:
            _retire(current["remove"], settings)
        result = run_records(current["records"], settings)
        return dict(id=approval_id, storage_bytes=storage_bytes(settings),
                    transferred_bytes=result["transferred_bytes"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["propose", "apply"])
    parser.add_argument("file", type=Path)
    parser.add_argument("--approve")
    args = parser.parse_args()
    settings = get_settings()
    if args.action == "propose":
        plan = propose(settings)
        with args.file.open("x", encoding="utf-8") as output:
            json.dump(plan, output, indent=2)
        print(f"Review {args.file} before approving {plan['id']}")
    else:
        print(json.dumps(apply_plan(json.loads(args.file.read_text()), args.approve, settings)))


if __name__ == "__main__":
    main()
