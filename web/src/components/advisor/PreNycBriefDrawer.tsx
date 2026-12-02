import { ChevronDown, FileText } from "lucide-react";
import { StatusBadge, TechBracketBox } from "@/components/ui/TechPrimitives";
import { formatIsoUtcShort } from "./formatters";
import type { PreNycBrief } from "./types";

interface PreNycBriefDrawerProps {
  brief: PreNycBrief | null;
  isOpen: boolean;
  onToggle: (nextOpen: boolean) => void;
}

export function PreNycBriefDrawer({ brief, isOpen, onToggle }: PreNycBriefDrawerProps) {
  return (
    <TechBracketBox className="bg-white">
      <details open={isOpen} className="group">
        <summary
          onClick={(e) => {
            e.preventDefault();
            onToggle(!isOpen);
          }}
          className="flex cursor-pointer list-none items-center justify-between gap-3 px-4 py-3.5 focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-[#0b0c0f] [&::-webkit-details-marker]:hidden"
        >
          <div className="flex flex-wrap items-center gap-2.5">
            <FileText aria-hidden="true" className="h-4 w-4 text-[#0b0c0f]" />
            <div>
              <span className="font-mono-tech block text-[10px] tracking-[0.16em] text-[#5c6370] uppercase">
                Daily Scheduled Brief
              </span>
              <h3 className="text-sm font-bold tracking-tight text-[#0b0c0f]">
                Latest 19:15 ICT Pre-NYC Brief
              </h3>
            </div>
            {brief ? (
              <div className="flex items-center gap-2 sm:ml-2">
                <span className="font-mono-tech tabular-nums border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] text-[#0b0c0f]">
                  {brief.brief_date_ict} ICT
                </span>
                <StatusBadge status={brief.status.toUpperCase()} />
              </div>
            ) : null}
          </div>

          <div className="flex items-center gap-3">
            {brief?.sent_at_utc ? (
              <span className="font-mono-tech tabular-nums hidden text-[10px] text-[#5c6370] uppercase sm:inline">
                {formatIsoUtcShort(brief.sent_at_utc)}
              </span>
            ) : null}
            <span className="font-mono-tech inline-flex items-center gap-1 border border-[#dde1e7] bg-[#f4f5f7] px-2 py-1 text-[10px] tracking-[0.12em] text-[#0b0c0f] uppercase">
              {isOpen ? "COLLAPSE" : "EXPAND"}
              <ChevronDown
                aria-hidden="true"
                className={`h-3.5 w-3.5 transition-transform ${isOpen ? "rotate-180" : ""}`}
              />
            </span>
          </div>
        </summary>

        <div className="border-t border-[#dde1e7] bg-[#f8fafc] p-4">
          {brief ? (
            <pre className="font-mono-tech overflow-x-auto whitespace-pre-wrap text-xs leading-relaxed text-[#0b0c0f]">
              {brief.rendered_text}
            </pre>
          ) : (
            <p className="font-mono-tech text-xs text-[#5c6370]">
              No 19:15 ICT Pre-NYC Brief has been generated yet.
            </p>
          )}
        </div>
      </details>
    </TechBracketBox>
  );
}
