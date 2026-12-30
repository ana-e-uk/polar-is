import type { AvailableProduct, Catalog, Dataset, QueryForm, Region } from "./types";
import { fallbackTitle, repositoryTitle, spatialResolutionTitle, variableTitle } from "./titles";

type Props = {
  catalog: Catalog;
  form: QueryForm;
  onChange: (form: QueryForm) => void;
  onSubmit: () => void;
  onShowAvailability: () => void;
  onCollapse: () => void;
  loading: boolean;
};

export default function QueryControls({ catalog, form, onChange, onSubmit, onShowAvailability, onCollapse, loading }: Props) {
  const repositories = catalog.repositories.filter((item) => item.datasets.length > 0);
  const availableDatasets = form.repository
    ? repositories.find((item) => item.name === form.repository)?.datasets ?? []
    : repositories.flatMap((item) => item.datasets);
  const datasets = Array.from(new Map(availableDatasets.map((item) => [item.name, item])).values());
  const selectedDataset = datasets.find((item) => item.name === form.dataset);
  const variables = Array.from(
    new Set((selectedDataset ? [selectedDataset] : datasets).flatMap((item) => item.variables)),
  ).sort();
  const scopedDatasets = selectedDataset ? [selectedDataset] : datasets;

  function initialParameters(dataset: Dataset | undefined, variable: string) {
    const variants = dataset?.variants_by_variable?.[variable];
    if (variants?.length) return variants[0];
    const parameters: QueryForm["additional_parameters"] = {};
    Object.entries(dataset?.additional_parameters ?? {}).forEach(([name, options]) => {
      if (options.length) parameters[name] = options[0];
    });
    return parameters;
  }

  function productsFor(nextDatasets: Dataset[], variable: string): AvailableProduct[] {
    const units = catalog.time_units.filter((unit) => nextDatasets.some((item) =>
      item.variables.includes(variable) && item.time_units.includes(unit)
    ));
    return units.flatMap((time_unit) =>
      catalog.coarseness_factors.map((coarseness_factor) => ({ variable, time_unit, coarseness_factor })),
    );
  }

  function withValidProduct(next: QueryForm, nextDatasets: Dataset[], variable: string): QueryForm {
    const products = productsFor(nextDatasets, variable);
    const exact = products.find((product) =>
      product.time_unit === next.time_unit
      && product.coarseness_factor === next.coarseness_factor
    );
    const selected = exact
      ?? products.find((product) => product.time_unit === next.time_unit)
      ?? products.find((product) => product.time_unit === "Source" && product.coarseness_factor === 1)
      ?? products[0];
    return selected ? {
      ...next,
      time_unit: selected.time_unit,
      coarseness_factor: selected.coarseness_factor,
    } : next;
  }

  const products = productsFor(scopedDatasets, form.variable);
  const timeUnits = catalog.time_units.filter((timeUnit) =>
    products.some((product) => product.time_unit === timeUnit)
  );
  const coarsenessFactors = catalog.coarseness_factors.filter((factor) =>
    products.some((product) => product.time_unit === form.time_unit && product.coarseness_factor === factor)
  );

  function changeRepository(repository: string) {
    const nextDatasets = repository
      ? repositories.find((item) => item.name === repository)?.datasets ?? []
      : repositories.flatMap((item) => item.datasets);
    const dataset = form.dataset && nextDatasets.some((item) => item.name === form.dataset)
      ? form.dataset
      : "";
    const scoped = dataset ? nextDatasets.filter((item) => item.name === dataset) : nextDatasets;
    const scopedVariables = Array.from(new Set(scoped.flatMap((item) => item.variables))).sort();
    const variable = scopedVariables.includes(form.variable) ? form.variable : scopedVariables[0] ?? "";
    onChange(withValidProduct(
      { ...form, repository, dataset, variable,
        additional_parameters: initialParameters(nextDatasets.find(item => item.name === dataset), variable) },
      scoped,
      variable,
    ));
  }

  function changeDataset(datasetName: string) {
    const dataset = datasets.find((item) => item.name === datasetName);
    const variable = !dataset || dataset.variables.includes(form.variable)
      ? form.variable : dataset.variables[0] ?? "";
    onChange(withValidProduct({
      ...form,
      dataset: datasetName,
      variable,
      additional_parameters: initialParameters(dataset, variable),
    }, dataset ? [dataset] : datasets, variable));
  }

  function changeRegion(name: keyof Region, value: string) {
    onChange({ ...form, region: { ...form.region, [name]: Number(value) } });
  }

  return (
    <section className="controls-panel data-object-card">
      <div className="controls-card-heading">
        <p className="eyebrow">Data object</p>
        <button className="icon-button sidebar-collapse-button" type="button" onClick={onCollapse} title="Collapse sidebar" aria-label="Collapse sidebar">›</button>
      </div>
      <button className="query-button sidebar-run-button" type="button" onClick={onSubmit} disabled={loading || !form.variable}>
        {loading ? "Running query…" : "Run query"}
      </button>
      <div className="controls-body">
        <div className="sidebar-control-grid">
          <div className="control-button-field"><span>Catalog</span><button className="availability-button" type="button" onClick={onShowAvailability}>Available data</button></div>
          <label>Repository<select value={form.repository} onChange={(e) => changeRepository(e.target.value)}><option value="">Any</option>{repositories.map((item) => <option key={item.name} value={item.name}>{repositoryTitle(item)}</option>)}</select></label>
          <label>Dataset<select value={form.dataset} onChange={(e) => changeDataset(e.target.value)}><option value="">All available</option>{datasets.map((item) => <option key={item.name} value={item.name}>{item.display_name ?? fallbackTitle(item.name)}</option>)}</select></label>
          <label>Variable<select required value={form.variable} onChange={(e) => {
            const variable = e.target.value;
            const parameters = !selectedDataset || selectedDataset.variants_by_variable
              ? initialParameters(selectedDataset, variable) : form.additional_parameters;
            onChange(withValidProduct({ ...form, variable, additional_parameters: parameters }, scopedDatasets, variable));
          }}><option value="">Select variable</option>{variables.map((item) => <option key={item} value={item}>{variableTitle(catalog, item)}</option>)}</select></label>
          <AdditionalParameters datasets={scopedDatasets} form={form} onChange={onChange} />
          <label>Start<input type="date" required value={form.time_start} onChange={(e) => onChange({ ...form, time_start: e.target.value })} /></label>
          <label>End<input type="date" required value={form.time_end} onChange={(e) => onChange({ ...form, time_end: e.target.value })} /></label>
          {(form.function === "find-time" || form.function === "find-area") && <>
            <label>Predicate<select value={form.predicate} onChange={(e) => onChange({ ...form, predicate: e.target.value })}><option value="gt">Greater than (&gt;)</option><option value="ge">Greater than or equal (≥)</option><option value="lt">Less than (&lt;)</option><option value="le">Less than or equal (≤)</option><option value="eq">Equal (=)</option><option value="ne">Not equal (≠)</option></select></label>
            <label>Filter value<input type="number" required step="any" value={form.filter_value} onChange={(e) => onChange({ ...form, filter_value: e.target.value })} placeholder="Enter a value" /></label>
          </>}
        </div>
        <fieldset className="bounds-grid">
          <legend>Region bounds</legend>
          {(["north", "south", "west", "east"] as const).map((name) => (
            <label key={name}>{fallbackTitle(name)}<input type="number" min={name === "north" || name === "south" ? -90 : -180} max={name === "north" || name === "south" ? 90 : 180} step="0.001" value={form.region[name]} onChange={(e) => changeRegion(name, e.target.value)} /></label>
          ))}
        </fieldset>
        <div className="choice-grid sidebar-choices">
          <SegmentedControl label="Spatial resolution" value={form.coarseness_factor} options={coarsenessFactors.map((item) => ({ value: item, label: spatialResolutionTitle(catalog, selectedDataset, item) }))} onChange={(value) => onChange({ ...form, coarseness_factor: Number(value) })} />
          <SegmentedControl label="Time resolution" value={form.time_unit} options={timeUnits.map((item) => ({
            value: item,
            label: item === "Source" && selectedDataset?.temporal_sampling.length
              ? `Source (${selectedDataset.temporal_sampling.join(" / ")})`
              : item,
          }))} onChange={(value) => {
            const timeUnit = String(value);
            const validFactors = products.filter((product) => product.time_unit === timeUnit).map((product) => product.coarseness_factor);
            onChange({
              ...form,
              time_unit: timeUnit,
              coarseness_factor: validFactors.includes(form.coarseness_factor) ? form.coarseness_factor : validFactors[0] ?? form.coarseness_factor,
            });
          }} />
          <SegmentedControl label="Function" value={form.function} options={catalog.functions.map((item) => ({ value: item, label: fallbackTitle(item), title: functionTooltip(item) }))} onChange={(value) => onChange({ ...form, function: String(value) })} />
          <SegmentedControl label="Aggregation" value={form.aggregation_method} options={catalog.aggregation_methods.map((item) => ({ value: item, label: fallbackTitle(item) }))} onChange={(value) => onChange({ ...form, aggregation_method: String(value) })} />
        </div>
      </div>
    </section>
  );
}

type SegmentedOption = { value: string | number; label: string; title?: string };

function SegmentedControl({ label, value, options, onChange }: { label: string; value: string | number; options: SegmentedOption[]; onChange: (value: string | number) => void }) {
  return (
    <fieldset className="segmented-field">
      <legend>{label}</legend>
      <div className="segmented-control">
        {options.map((option) => (
          <button key={String(option.value)} type="button" className={String(value) === String(option.value) ? "active" : ""} title={option.title} onClick={() => onChange(option.value)}>{option.label}</button>
        ))}
      </div>
    </fieldset>
  );
}

function functionTooltip(value: string): string {
  return {
    timeseries: "Aggregate over the region and show one value per time point.",
    heatmap: "Aggregate over time and show one value per spatial cell.",
    "find-time": "Return only timestamps and values that pass the filter.",
    "find-area": "Return only locations and values that pass the filter.",
    "get-data": "Return the selected data without a derived visualization.",
  }[value] ?? fallbackTitle(value);
}

function AdditionalParameters({ datasets, form, onChange }: { datasets: Dataset[]; form: QueryForm; onChange: (form: QueryForm) => void }) {
  const variants = form.dataset ? datasets[0]?.variants_by_variable?.[form.variable] : undefined;
  if (variants?.some(parameters => Object.keys(parameters).length)) {
    return <label>Variant<select value={JSON.stringify(form.additional_parameters)}
      onChange={e => onChange({ ...form, additional_parameters: JSON.parse(e.target.value) })}>
      {variants.map(parameters => <option key={JSON.stringify(parameters)} value={JSON.stringify(parameters)}>
        {Object.entries(parameters).map(([key, value]) => fallbackTitle(key) + " " + value).join(", ") || "Default"}
      </option>)}
    </select></label>;
  }
  const filters: Record<string, Set<string | number>> = {};
  for (const dataset of datasets.filter((d) => d.variables.includes(form.variable))) {
    for (const [key, values] of Object.entries(dataset.additional_parameters)) {
      filters[key] = new Set([...(filters[key] ?? []), ...values]);
    }
    for (const variant of dataset.variants_by_variable?.[form.variable] ?? []) {
      for (const [key, value] of Object.entries(variant)) (filters[key] ??= new Set()).add(value);
    }
  }
  return <>{Object.entries(filters).map(([name, options]) => (
    <label key={name}>{fallbackTitle(name)}
      <select value={String(form.additional_parameters[name] ?? "")} onChange={(e) => {
        const value = [...options].find((item) => String(item) === e.target.value);
        const parameters = { ...form.additional_parameters };
        if (value === undefined) delete parameters[name];
        else parameters[name] = value;
        onChange({ ...form, additional_parameters: parameters });
      }}>
        {!form.dataset && <option value="">Any</option>}
        {[...options].map((item) => <option key={String(item)} value={String(item)}>{fallbackTitle(String(item))}</option>)}
      </select>
    </label>
  ))}</>;
}
