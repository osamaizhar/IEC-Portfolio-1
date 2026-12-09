import { File, FileCode, FileSpreadsheet, FileText, Presentation } from "lucide-react";

/** One icon per family of formats, so the list scans by type at a glance. */
export function FileTypeIcon({ type, className = "size-4" }: { type: string; className?: string }) {
  const props = { "aria-hidden": true, className };
  switch (type) {
    case "xlsx":
    case "csv":
      return <FileSpreadsheet {...props} />;
    case "pptx":
      return <Presentation {...props} />;
    case "html":
      return <FileCode {...props} />;
    case "pdf":
    case "docx":
    case "txt":
    case "md":
      return <FileText {...props} />;
    default:
      return <File {...props} />;
  }
}
