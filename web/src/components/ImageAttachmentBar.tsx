import { useEffect, useMemo, useRef, type ClipboardEvent } from "react";
import { IconClose, IconPlus } from "./Icons";

const SUPPORTED_IMAGE_MIME: Record<string, string> = {
  "image/png": ".png",
  "image/jpeg": ".jpg",
  "image/webp": ".webp",
};

const GENERIC_CLIPBOARD_NAMES = new Set(["image.png", "image.jpg", "image.jpeg", "image.webp", "blob"]);

export function extractPastedImages(
  event: ClipboardEvent,
  nextSeq: () => number,
  prefix = "审阅截图",
): File[] {
  const items = event.clipboardData?.items;
  if (!items) return [];
  const added: File[] = [];
  for (const item of Array.from(items)) {
    const ext = item.kind === "file" ? SUPPORTED_IMAGE_MIME[item.type] : undefined;
    if (!ext) continue;
    const blob = item.getAsFile();
    if (!blob) continue;
    const seq = nextSeq();
    const rawName = (blob.name || "").trim();
    const isGeneric = !rawName || GENERIC_CLIPBOARD_NAMES.has(rawName.toLowerCase());
    const name = !isGeneric && /\.(png|jpe?g|webp)$/i.test(rawName) ? rawName : `${prefix}-${seq}${ext}`;
    added.push(new File([blob], name, { type: item.type }));
  }
  return added;
}

export function appendUniqueFiles(prev: File[], incoming: FileList | File[] | null): File[] {
  if (!incoming) return prev;
  const added = Array.from(incoming);
  if (!added.length) return prev;
  const seen = new Set(prev.map((f) => `${f.name}:${f.size}:${f.lastModified}`));
  const next = [...prev];
  for (const file of added) {
    const key = `${file.name}:${file.size}:${file.lastModified}`;
    if (!seen.has(key)) {
      seen.add(key);
      next.push(file);
    }
  }
  return next;
}

export function ImageAttachmentBar({
  images,
  disabled,
  label = "附带截图",
  onAdd,
  onRemove,
}: {
  images: File[];
  disabled?: boolean;
  label?: string;
  onAdd: (files: FileList | File[] | null) => void;
  onRemove: (index: number) => void;
}) {
  const inputRef = useRef<HTMLInputElement>(null);

  const previews = useMemo(() => images.map((file) => URL.createObjectURL(file)), [images]);

  useEffect(() => {
    return () => {
      for (const url of previews) URL.revokeObjectURL(url);
    };
  }, [previews]);

  return (
    <div className="form-stack" style={{ gap: 8 }}>
      <input
        ref={inputRef}
        type="file"
        multiple
        hidden
        accept=".png,.jpg,.jpeg,.webp"
        onChange={(event) => {
          onAdd(event.target.files);
          event.target.value = "";
        }}
      />
      <div className="inline-actions" style={{ gap: 8 }}>
        <button
          type="button"
          className="secondary compact"
          disabled={disabled}
          onClick={() => inputRef.current?.click()}
        >
          <IconPlus size={12} />
          <span>{label}</span>
        </button>
        <span className="field-hint">
          {images.length > 0
            ? `已附 ${images.length} 张截图（支持继续 Ctrl+V 粘贴）`
            : "支持在意见框内直接 Ctrl+V 粘贴截图"}
        </span>
      </div>
      {images.length > 0 && (
        <div className="upload-image-strip">
          {images.map((file, idx) => (
            <div key={`${file.name}-${file.size}-${idx}`} className="upload-image-card">
              <img src={previews[idx]} alt={file.name} />
              <button
                type="button"
                className="upload-image-remove"
                disabled={disabled}
                aria-label={`移除 ${file.name}`}
                onClick={() => onRemove(idx)}
              >
                <IconClose size={11} />
              </button>
              <span className="upload-image-name" title={file.name}>
                {file.name}
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
