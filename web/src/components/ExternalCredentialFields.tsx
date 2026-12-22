import type { CredentialInput } from "../api/external";

interface Props {
  inputs: Record<string, string[]>;
  values: CredentialInput;
  onChange: (values: CredentialInput) => void;
  disabled: boolean;
}

export function ExternalCredentialFields({ inputs, values, onChange, disabled }: Props) {
  const entries = Object.entries(inputs).flatMap(([resource, names]) =>
    names.map((name) => ({ resource, name })),
  );
  if (!entries.length) return null;
  return (
    <details>
      <summary>单次凭证</summary>
      <div className="req-input-grid">
        {entries.map(({ resource, name }) => (
          <label className="field-label" key={resource + ":" + name}>
            <span>{resource} · {name}</span>
            <input
              type="password"
              autoComplete="off"
              disabled={disabled}
              value={values[resource]?.[name] ?? ""}
              onChange={(event) => {
                const next = { ...values[resource] };
                if (event.target.value) next[name] = event.target.value;
                else delete next[name];
                onChange({ ...values, [resource]: next });
              }}
            />
          </label>
        ))}
      </div>
    </details>
  );
}
