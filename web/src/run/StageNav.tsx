import { Stage, Tone } from "./model";

export interface StageNavItem {
  id: Stage;
  title: string;
  tone: Tone;
  statusLabel: string;
  meta: string;
}

interface Props {
  items: StageNavItem[];
  selected: Stage;
  onSelect: (stage: Stage) => void;
  ariaLabel?: string;
}

export function StageNav({ items, selected, onSelect, ariaLabel = "工作阶段" }: Props) {
  return (
    <nav className="stage-nav" aria-label={ariaLabel}>
      {items.map((item, idx) => (
        <button
          type="button"
          className="stage-card"
          key={item.id}
          aria-pressed={item.id === selected}
          onClick={() => onSelect(item.id)}
        >
          <span className="stage-card-left">
            <span className="stage-index">0{idx + 1}</span>
            <span className="stage-card-info">
              <strong>{item.title}</strong>
              <span className={`stage-state ${item.tone}`}>
                <span aria-hidden="true" />
                {item.statusLabel}
              </span>
            </span>
          </span>
          <span className="stage-card-meta">{item.meta}</span>
        </button>
      ))}
    </nav>
  );
}
