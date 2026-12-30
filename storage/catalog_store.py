"""SQLite catalog for a single published store or an isolated ingestion stage."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from functools import lru_cache
import json
import sqlite3

from storage.catalog import CATALOG_SCHEMA_VERSION
from storage.hierarchy import AGGREGATION_VERSION, DAY_DEFINITION, RESOLUTIONS, next_time_label


_SCHEMA = """
CREATE TABLE grids (
    grid_id TEXT PRIMARY KEY, grid_type TEXT NOT NULL, shape_y INTEGER NOT NULL,
    shape_x INTEGER NOT NULL, relative_path TEXT NOT NULL
);
CREATE TABLE datasets (
    dataset_variant_id TEXT PRIMARY KEY, repository TEXT NOT NULL, dataset TEXT NOT NULL,
    parameters TEXT NOT NULL, display_name TEXT, UNIQUE(repository, dataset, parameters)
);
CREATE TABLE policies (id INTEGER PRIMARY KEY, levels TEXT NOT NULL UNIQUE);
CREATE TABLE variables (
    id INTEGER PRIMARY KEY, dataset_variant_id TEXT NOT NULL REFERENCES datasets,
    variable TEXT NOT NULL, grid_id TEXT NOT NULL REFERENCES grids,
    native TEXT NOT NULL, phase_seconds INTEGER NOT NULL, spatial_resolution TEXT,
    units TEXT, aggregation TEXT NOT NULL, combined INTEGER NOT NULL,
    policy INTEGER NOT NULL REFERENCES policies, UNIQUE(dataset_variant_id, variable)
);
CREATE INDEX variable_name ON variables(variable);
CREATE TABLE levels (
    id INTEGER PRIMARY KEY, temporal_resolution TEXT NOT NULL, coarseness_factor INTEGER NOT NULL,
    UNIQUE(temporal_resolution, coarseness_factor)
);
CREATE TABLE windows (
    id INTEGER PRIMARY KEY, grid_y_start INTEGER NOT NULL, grid_y_stop INTEGER NOT NULL,
    grid_x_start INTEGER NOT NULL, grid_x_stop INTEGER NOT NULL,
    UNIQUE(grid_y_start, grid_y_stop, grid_x_start, grid_x_stop)
);
CREATE TABLE series (
    id INTEGER PRIMARY KEY, series_id TEXT NOT NULL UNIQUE,
    variable_id INTEGER NOT NULL REFERENCES variables, tile INTEGER NOT NULL REFERENCES windows,
    policy INTEGER NOT NULL REFERENCES policies, UNIQUE(variable_id, tile)
);
CREATE TABLE support (
    series_key INTEGER NOT NULL REFERENCES series, month TEXT NOT NULL,
    relative_path TEXT NOT NULL, size_bytes INTEGER NOT NULL, revision TEXT NOT NULL,
    shared_extrema INTEGER NOT NULL, observations TEXT NOT NULL, time_ranges TEXT NOT NULL,
    pending_ranges TEXT, day_revisions TEXT, dependencies TEXT,
    PRIMARY KEY(series_key, month)
) WITHOUT ROWID;
CREATE TABLE statistics (id INTEGER PRIMARY KEY, names TEXT NOT NULL UNIQUE);
CREATE TABLE combination_pending (
    variable TEXT NOT NULL, parameters TEXT NOT NULL, day TEXT NOT NULL,
    PRIMARY KEY(variable, parameters, day)
) WITHOUT ROWID;
CREATE TABLE combination_policy (id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL);
-- Level 0 counts continuation files. User-facing hierarchy levels have positive IDs.
CREATE TABLE storage_totals (
    level INTEGER PRIMARY KEY, files INTEGER NOT NULL, bytes INTEGER NOT NULL
);
CREATE TRIGGER support_added AFTER INSERT ON support BEGIN
    INSERT INTO storage_totals VALUES (0, 1, NEW.size_bytes)
    ON CONFLICT(level) DO UPDATE SET files=files+1, bytes=bytes+NEW.size_bytes;
END;
CREATE TRIGGER support_removed AFTER DELETE ON support BEGIN
    UPDATE storage_totals SET files=files-1, bytes=bytes-OLD.size_bytes WHERE level=0;
END;
CREATE TABLE partitions (
    partition_id TEXT PRIMARY KEY, series_key INTEGER NOT NULL REFERENCES series,
    level INTEGER NOT NULL REFERENCES levels, bounds INTEGER NOT NULL REFERENCES windows,
    fields INTEGER NOT NULL REFERENCES statistics, time_start TEXT NOT NULL, time_end TEXT NOT NULL,
    time_stop TEXT NOT NULL, time_ranges TEXT NOT NULL, relative_path TEXT NOT NULL,
    revision TEXT NOT NULL, size_bytes INTEGER NOT NULL, stale INTEGER NOT NULL
);
CREATE TRIGGER partition_added AFTER INSERT ON partitions BEGIN
    INSERT INTO storage_totals VALUES (NEW.level, 1, NEW.size_bytes)
    ON CONFLICT(level) DO UPDATE SET files=files+1, bytes=bytes+NEW.size_bytes;
END;
CREATE TRIGGER partition_removed AFTER DELETE ON partitions BEGIN
    UPDATE storage_totals SET files=files-1, bytes=bytes-OLD.size_bytes WHERE level=OLD.level;
END;
CREATE INDEX partition_interval ON partitions(series_key, level, time_start, time_stop);
"""


@lru_cache(maxsize=1)
def empty_catalog_bytes():
    """Measure the fixed SQLite schema cost with this runtime's default page size."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(_SCHEMA)
        return db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@contextmanager
def open_catalog(settings, *, write=False):
    """Use one transaction per batch. Reads of a fresh store create no files."""
    path = settings.catalog_db
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not path.exists()
    if fresh:
        legacy = path.parent / "metadata.jsonl"
        if legacy.is_file() and legacy.stat().st_size:
            raise ValueError("Existing JSONL catalog found. Initialize a fresh Polaris data root.")
    location = path if write else (":memory:" if fresh else path.resolve().as_uri() + "?mode=ro")
    with closing(sqlite3.connect(location, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        # REPLACE must subtract the previous row before counting its replacement.
        db.execute("PRAGMA recursive_triggers=ON")
        with db:
            if fresh:
                db.executescript("BEGIN;\n" + _SCHEMA)
                db.execute(f"PRAGMA user_version={CATALOG_SCHEMA_VERSION}")
            else:
                db.execute("BEGIN")
                if db.execute("PRAGMA user_version").fetchone()[0] != CATALOG_SCHEMA_VERSION:
                    raise ValueError("Unsupported Polaris catalog schema")
            catalog = Catalog(db)
            yield catalog
        if write and hasattr(settings, "_stage"):
            settings._stage.files.update(catalog.changed_files)


def _where(clauses):
    return " WHERE " + " AND ".join(clauses) if clauses else ""


def _bounds(clauses, args, windows, alias="w"):
    """Apply the same outward-rounded bucket windows to products and continuation tiles."""
    if windows is None:
        return
    if not windows:
        clauses.append("0")
        return
    # Keep large custom bucket grids below SQLite expression and bind limits.
    # The planner still intersects the original windows after this envelope filter.
    if len(windows) > 100:
        y, bottom, x, right = zip(*windows)
        windows = [(min(y), max(bottom), min(x), max(right))]
    clauses.append("(" + " OR ".join(
        f"({alias}.grid_y_start < ? AND {alias}.grid_y_stop > ? "
        f"AND {alias}.grid_x_start < ? AND {alias}.grid_x_stop > ?)"
        for _ in windows
    ) + ")")
    for y, bottom, x, right in windows:
        args.extend((bottom, y, right, x))


class Catalog:
    """Link stable storage identities to compact relational keys in this snapshot."""

    def __init__(self, db):
        self.db = db
        self.changed_files = {}

    def _key(self, table, **fields):
        """Intern a repeated policy, grid window, level or statistics list."""
        names = ", ".join(fields)
        values = tuple(fields.values())
        where = " AND ".join(f"{k}=?" for k in fields)
        row = self.db.execute(f"SELECT id FROM {table} WHERE {where}", values).fetchone()
        if row:
            return row[0]
        marks = ",".join("?" for _ in fields)
        return self.db.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", values).lastrowid

    def save_grid(self, record):
        self.db.execute("""INSERT INTO grids VALUES
            (:grid_id, :grid_type, :shape_y, :shape_x, :relative_path)
            ON CONFLICT(grid_id) DO NOTHING""", record.to_dict())

    def grids(self):
        return [dict(r, schema_version=CATALOG_SCHEMA_VERSION)
                for r in self.db.execute("SELECT * FROM grids ORDER BY grid_id")]

    def save_variable(self, variant, info, meta):
        """Save the policy once, preserving the applied policy of each existing tile."""
        params = _json(variant.additional_parameters)
        self.db.execute("""INSERT INTO datasets VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(dataset_variant_id) DO NOTHING""",
            (variant.dataset_variant_id, variant.repository, variant.dataset, params, variant.display_name))
        self.db.execute("""INSERT INTO variables
            (dataset_variant_id, variable, grid_id, native, phase_seconds,
             spatial_resolution, units, aggregation, combined, policy)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dataset_variant_id, variable) DO UPDATE SET policy=excluded.policy""",
            (variant.dataset_variant_id, info["variable"], info["grid_id"],
             meta["source_temporal_resolution"], info["phase_seconds"], _json(meta["spatial_resolution"]),
             meta["units"], meta["aggregation"], bool(info.get("combined")),
             self._key("policies", levels=_json(meta["levels"]))))

    def variables(self, *, variant=None, variable=None, dataset=None):
        """Read one row per managed field, independently of the number of partitions."""
        clauses, args = [], []
        for column, value in (("v.dataset_variant_id", variant), ("v.variable", variable),
                              ("d.dataset", dataset)):
            if value is not None:
                clauses.append(f"{column}=?")
                args.append(value)
        rows = self.db.execute("""SELECT d.*, v.variable, v.grid_id, g.grid_type,
            v.native AS temporal_resolution, v.phase_seconds, v.spatial_resolution, v.units,
            v.aggregation, v.combined, p.levels FROM variables v
            JOIN datasets d USING(dataset_variant_id) JOIN grids g USING(grid_id)
            JOIN policies p ON v.policy=p.id""" + _where(clauses) + " ORDER BY v.id", args)
        return [self._variable(r) for r in rows]

    @staticmethod
    def _variable(row):
        r = dict(row)
        r["additional_parameters"] = json.loads(r.pop("parameters"))
        for key in ("spatial_resolution", "levels"):
            r[key] = json.loads(r[key])
        if r.pop("combined"):
            r["combined"] = True
        return r

    def datasets(self, **filters):
        result = {}
        for r in self.variables(**filters):
            key = r["dataset_variant_id"]
            entry = result.setdefault(key, dict(
                dataset_variant_id=key, repository=r["repository"], dataset=r["dataset"],
                additional_parameters=r["additional_parameters"], display_name=r["display_name"],
                schema_version=CATALOG_SCHEMA_VERSION, variables={},
            ))
            entry["variables"][r["variable"]] = dict(
                source_temporal_resolution=r["temporal_resolution"], units=r["units"],
                spatial_resolution=r["spatial_resolution"], aggregation=r["aggregation"],
                levels=r["levels"], aggregation_version=AGGREGATION_VERSION,
                day_definition=DAY_DEFINITION,
            )
        return list(result.values())

    def policy(self, variant, variable):
        rows = self.datasets(variant=variant, variable=variable)
        return rows[0]["variables"][variable] if rows else {}

    def applied_levels(self, series):
        """A tile may not have been revisited since its variable gained new levels."""
        row = self.db.execute("""SELECT levels FROM policies p JOIN series s ON s.policy=p.id
            WHERE s.series_id=?""", (series,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_series(self, variant, info):
        """Map a source tile to the current policy after reading its previous levels."""
        y, x = info["grid_y_start"], info["grid_x_start"]
        ny, nx = info["shape"]
        tile = self._key("windows", grid_y_start=y, grid_y_stop=y+ny, grid_x_start=x, grid_x_stop=x+nx)
        result = self.db.execute("""INSERT INTO series(series_id, variable_id, tile, policy)
            SELECT ?, id, ?, policy FROM variables WHERE dataset_variant_id=? AND variable=?
                AND grid_id=? AND phase_seconds=?
            ON CONFLICT(series_id) DO UPDATE SET policy=excluded.policy""",
            (info["series_id"], tile, variant, info["variable"], info["grid_id"], info["phase_seconds"]))
        if result.rowcount != 1:
            raise ValueError("Tile grid or timestamp alignment differs from the registered variable")

    def save_support(self, r):
        """Write only the monthly continuation state and its combination dependencies."""
        self.db.execute("""INSERT OR REPLACE INTO support VALUES (
            (SELECT id FROM series WHERE series_id=?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (r["series_id"], r["month"], r["relative_path"], r["size_bytes"], r["revision"],
             bool(r.get("shared_extrema")), _json(r["observations"]), _json(r["time_ranges"]),
             *(_json(r[k]) if k in r else None for k in ("pending_ranges", "day_revisions", "dependencies"))))
        self.changed_files[r["relative_path"]] = r["size_bytes"]

    def delete_support(self, series, month):
        row = self.db.execute("""DELETE FROM support WHERE series_key=(SELECT id FROM series WHERE series_id=?)
            AND month=? RETURNING relative_path""", (series, month)).fetchone()
        if row:
            self.changed_files[row[0]] = None

    def queue_combination(self, info, parameters, days):
        """Queue changed days once, even when many source tiles touch them."""
        other = self.db.execute("""SELECT 1 FROM variables v JOIN datasets d USING(dataset_variant_id)
            WHERE v.variable=? AND NOT v.combined AND (d.repository, d.dataset)<>(?, ?) LIMIT 1""",
            (info["variable"], info["repository"], info["dataset"])).fetchone()
        if other:
            self.db.executemany("INSERT OR IGNORE INTO combination_pending VALUES (?, ?, ?)",
                                ((info["variable"], _json(parameters), day) for day in days))

    def pending_combinations(self, revision):
        """Reconsider all compatible inputs only when the combination policy changes."""
        previous = self.db.execute("SELECT revision FROM combination_policy").fetchone()
        if previous and previous[0] != revision:
            return None
        return self.db.execute("SELECT variable, parameters, day FROM combination_pending").fetchall()

    def combination_months(self):
        """List multi-dataset variable/month pairs without decoding any timestamps."""
        return self.db.execute("""SELECT v.variable, m.month FROM variables v
            JOIN datasets d USING(dataset_variant_id)
            JOIN series s ON s.variable_id=v.id JOIN support m ON m.series_key=s.id
            WHERE v.combined=0 GROUP BY v.variable, m.month
            HAVING min(d.dataset)<>max(d.dataset) OR min(d.repository)<>max(d.repository)
            ORDER BY v.variable, m.month""").fetchall()

    def finish_combination(self, revision):
        """A completed check includes days without overlap. Failed runs leave work queued."""
        self.db.execute("DELETE FROM combination_pending")
        self.db.execute("INSERT OR REPLACE INTO combination_policy VALUES (1, ?)", (revision,))

    def contributors(self, series, month):
        """Read only the daily attribution for a selected combined month."""
        row = self.db.execute("""SELECT dependencies FROM support
            WHERE series_key=(SELECT id FROM series WHERE series_id=?) AND month=?""",
            (series, month)).fetchone()
        return json.loads(row[0]) if row and row[0] else {}

    def support(self, *, series=None, variable=None, variant=None, first=None, last=None,
                combined=None, windows=None, flags_only=False):
        """Select relevant series and months before decoding any timestamp or revision lists."""
        clauses, args = [], []
        for clause, value in (("s.series_id=?", series), ("v.variable=?", variable),
                              ("v.dataset_variant_id=?", variant), ("m.month>=?", first),
                              ("m.month<=?", last), ("v.combined=?", combined)):
            if value is not None:
                clauses.append(clause)
                args.append(value)
        _bounds(clauses, args, windows)
        base = """ FROM variables v JOIN series s ON s.variable_id=v.id
            JOIN windows w ON w.id=s.tile CROSS JOIN support m ON m.series_key=s.id"""
        if flags_only:
            return [dict(r) for r in self.db.execute("""SELECT s.series_id, m.month, m.shared_extrema,
                v.phase_seconds, v.combined""" + base + _where(clauses), args)]
        rows = self.db.execute("""SELECT s.series_id, d.repository, d.dataset, d.parameters,
            v.variable, v.grid_id, g.grid_type, v.native AS temporal_resolution, v.phase_seconds,
            v.spatial_resolution, v.units, v.aggregation, v.combined, p.levels,
            w.grid_y_start, w.grid_x_start, w.grid_y_stop, w.grid_x_stop, m.*""" + base + """
            JOIN datasets d USING(dataset_variant_id) JOIN grids g USING(grid_id)
            JOIN policies p ON s.policy=p.id""" + _where(clauses) + " ORDER BY s.series_id,m.month", args)
        result = []
        for row in rows:
            r = self._variable(row)
            del r["series_key"]
            r["shape"] = [r.pop(f"grid_{d}_stop") - r[f"grid_{d}_start"] for d in ("y", "x")]
            r["shared_extrema"] = bool(r["shared_extrema"])
            for k in ("observations", "time_ranges", "pending_ranges", "day_revisions", "dependencies"):
                value = r.pop(k)
                if value is not None:
                    r[k] = json.loads(value)
            result.append(r)
        return result

    def save_product(self, r):
        bounds = self._key("windows", **{k: r[k] for k in (
            "grid_y_start", "grid_y_stop", "grid_x_start", "grid_x_stop")})
        level = self._key("levels", temporal_resolution=r["temporal_resolution"],
                          coarseness_factor=r["coarseness_factor"])
        fields = self._key("statistics", names=_json(r["statistics"]))
        stop = next_time_label(datetime.fromisoformat(r["time_end"]), r["cadence"])
        self.db.execute("""INSERT OR REPLACE INTO partitions VALUES (
            ?, (SELECT id FROM series WHERE series_id=?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (r["partition_id"], r["series_id"], level, bounds, fields, r["time_start"], r["time_end"],
             stop.isoformat(), _json(r["time_ranges"]), r["relative_path"], r["revision"],
             r["size_bytes"], r["stale"]))
        self.changed_files[r["relative_path"]] = r["size_bytes"]

    def delete_product(self, pid):
        row = self.db.execute("DELETE FROM partitions WHERE partition_id=? RETURNING relative_path", (pid,)).fetchone()
        if row:
            self.changed_files[row[0]] = None

    def mark_stale(self, pid):
        self.db.execute("UPDATE partitions SET stale=1 WHERE partition_id=?", (pid,))

    def products(self, *, pid=None, series=None, variant=None, variable=None,
                 start=None, stop=None, windows=None, level=None):
        """Find intersecting half-open intervals, including parents labeled before the query."""
        clauses, args = [], []
        for clause, value in (("p.partition_id=?", pid), ("s.series_id=?", series),
                              ("v.dataset_variant_id=?", variant), ("v.variable=?", variable),
                              ("p.time_stop>?", start), ("p.time_start<?", stop)):
            if value is not None:
                clauses.append(clause)
                args.append(value)
        if level:
            clauses.extend(("l.temporal_resolution=?", "l.coarseness_factor=?"))
            args.extend(level)
        # A compacted product can cover less than its tile. Filter the tile
        # before the partition index seek, then refine against the actual bounds.
        joins = " JOIN partitions p ON p.series_key=s.id JOIN levels l ON l.id=p.level"
        if windows is not None or start is not None:
            joins = """ JOIN windows tile ON tile.id=s.tile
                        CROSS JOIN levels l CROSS JOIN partitions p
                        ON p.series_key=s.id AND p.level=l.id"""
            _bounds(clauses, args, windows, "tile")
        if start is not None:
            # Monthly files may contain a native label crossing a month boundary.
            # Month and Year products are in annual files, as in partition_periods.
            earliest = datetime.fromisoformat(start)
            prior = earliest - timedelta(days=7) if earliest.year > 1 else earliest
            clauses.append("""p.time_start >= CASE
                WHEN l.temporal_resolution IN ('Month','Year') OR v.native='1YS' THEN ?
                WHEN l.temporal_resolution='Source' AND (v.native='1W' OR v.phase_seconds<>0) THEN ?
                ELSE ? END""")
            args.extend((start[:4], prior.isoformat()[:7], start[:7]))
        _bounds(clauses, args, windows)
        rows = self.db.execute("""SELECT p.partition_id, s.series_id, v.dataset_variant_id, v.variable,
            v.grid_id, v.native, v.aggregation, l.temporal_resolution, l.coarseness_factor,
            w.grid_y_start, w.grid_y_stop, w.grid_x_start, w.grid_x_stop, p.time_start, p.time_end,
            p.relative_path, p.revision, p.size_bytes, p.stale, p.time_ranges, f.names AS statistics
            FROM variables v JOIN series s ON s.variable_id=v.id"""
            + joins + """ JOIN windows w ON w.id=p.bounds JOIN statistics f ON f.id=p.fields"""
            + _where(clauses) + " ORDER BY p.partition_id", args)
        result = []
        for row in rows:
            r = dict(row)
            r["cadence"] = RESOLUTIONS.get(r["temporal_resolution"], r.pop("native"))
            r["time_ranges"] = json.loads(r["time_ranges"])
            r["statistics"] = json.loads(r["statistics"])
            r["stale"] = bool(r["stale"])
            result.append(dict(r, schema_version=CATALOG_SCHEMA_VERSION, aggregation_version=AGGREGATION_VERSION))
        return result

    def retire_levels(self, variant, variable, drop):
        """Remove the approved levels from the variable and each tile's applied policy."""
        field = self.db.execute("SELECT id, policy FROM variables WHERE dataset_variant_id=? AND variable=?",
                                (variant, variable)).fetchone()
        policies = self.db.execute("""SELECT id, levels FROM policies WHERE id=? OR id IN
            (SELECT policy FROM series WHERE variable_id=?)""", (field["policy"], field["id"])).fetchall()
        for policy in policies:
            keep = [level for level in json.loads(policy["levels"]) if level not in drop]
            if not keep and policy["id"] == field["policy"]:
                raise ValueError("Cannot remove the last managed level")
            key = self._key("policies", levels=_json(keep))
            args = (key, field["id"], policy["id"])
            self.db.execute("UPDATE series SET policy=? WHERE variable_id=? AND policy=?", args)
            self.db.execute("UPDATE variables SET policy=? WHERE id=? AND policy=?", args)

    def inventory(self):
        """Project only the partition columns required for a storage review."""
        return self.db.execute("""SELECT v.dataset_variant_id, v.variable, v.combined,
            l.temporal_resolution, l.coarseness_factor, p.partition_id, p.size_bytes,
            p.time_start, p.time_end FROM partitions p JOIN series s ON s.id=p.series_key
            JOIN variables v ON v.id=s.variable_id JOIN levels l ON l.id=p.level
            ORDER BY p.partition_id""")

    def available_levels(self):
        return self.db.execute("""SELECT DISTINCT d.repository, d.dataset, v.variable,
            l.temporal_resolution, l.coarseness_factor FROM partitions p
            JOIN levels l ON l.id=p.level JOIN series s ON s.id=p.series_key
            JOIN variables v ON v.id=s.variable_id JOIN datasets d USING(dataset_variant_id)
            WHERE p.stale=0""")

    def envelopes(self):
        return self.db.execute("""SELECT v.dataset_variant_id, v.variable, v.grid_id,
            w.grid_y_start, w.grid_y_stop, w.grid_x_start, w.grid_x_stop,
            min(p.time_start) AS time_start, max(p.time_end) AS time_end
            FROM partitions p JOIN series s ON s.id=p.series_key JOIN variables v ON v.id=s.variable_id
            JOIN windows w ON w.id=p.bounds WHERE p.stale=0 GROUP BY v.id, p.bounds""")

    def partition_count(self):
        return self.db.execute("SELECT coalesce(sum(files), 0) FROM storage_totals WHERE level>0").fetchone()[0]

    def product_totals(self):
        """Read one count and byte total per stored hierarchy level."""
        return self.db.execute("""SELECT temporal_resolution, coarseness_factor, files, bytes
            FROM storage_totals t JOIN levels l ON t.level=l.id WHERE files>0""").fetchall()

    def managed_file_bytes(self):
        """Count products and continuation state including replacements and withdrawals."""
        return self.db.execute("SELECT coalesce(sum(bytes), 0) FROM storage_totals").fetchone()[0]

    def has_support(self):
        return self.db.execute("SELECT 1 FROM support LIMIT 1").fetchone() is not None

    def validated_support_paths(self):
        """Check relational integrity before using joins to verify the published files."""
        if self.db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Catalog references an unknown record")
        totals = self.db.execute("SELECT * FROM storage_totals WHERE files<>0 OR bytes<>0 ORDER BY level")
        expected = self.db.execute("""SELECT level, count(*), sum(size_bytes)
            FROM (SELECT 0 AS level, size_bytes FROM support UNION ALL SELECT level, size_bytes FROM partitions)
            GROUP BY level ORDER BY level""")
        if list(map(tuple, totals)) != list(map(tuple, expected)):
            raise ValueError("Catalog storage totals disagree with managed files")
        return self.db.execute("""SELECT s.series_id, m.relative_path, m.size_bytes
            FROM series s JOIN support m ON s.id=m.series_key""").fetchall()
