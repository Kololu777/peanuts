import { useState } from "react";
import { Check, Copy, X } from "lucide-react";
import type { CloudPromptResponse } from "../types";

interface PromptModalProps {
  data: CloudPromptResponse;
  onClose: () => void;
}

export function PromptModal({ data, onClose }: PromptModalProps) {
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(data.prompt);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div className="modal-backdrop" role="dialog" aria-modal="true" onClick={onClose}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div>
            <h2>Cloud Crawl Prompt: {data.source_name}</h2>
            <p className="modal-meta">
              {data.provider && <span className="pill">{data.provider}</span>}
              {data.github_repo && <span className="pill">{data.github_repo}</span>}
              {data.output_file && <span className="pill">{data.output_file}</span>}
            </p>
          </div>
          <button className="icon-btn" onClick={onClose} aria-label="Close">
            <X size={18} />
          </button>
        </div>
        <pre className="prompt-pre">{data.prompt}</pre>
        <div className="modal-footer">
          <span className="hint-text">
            Claude Cloud (<code>claude.ai/code/routines</code>) や Codex Cloud にそのまま貼り付けられます
          </span>
          <button className="primary-btn" onClick={handleCopy}>
            {copied ? <Check size={15} /> : <Copy size={15} />}
            <span>{copied ? "Copied" : "Copy Prompt"}</span>
          </button>
        </div>
      </div>
    </div>
  );
}
