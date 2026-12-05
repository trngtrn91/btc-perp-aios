"use client";

import { useState, type FormEvent } from "react";
import { Plus, Radio, X } from "lucide-react";
import { TechBracketBox } from "@/components/ui/TechPrimitives";

interface TelethonWatchlistCardProps {
  available: boolean;
  watchChats: string[];
  isBusy: boolean;
  onAdd: (chat: string) => Promise<boolean>;
  onRemove: (chat: string) => Promise<void>;
}

export function TelethonWatchlistCard({
  available,
  watchChats,
  isBusy,
  onAdd,
  onRemove,
}: TelethonWatchlistCardProps) {
  const [input, setInput] = useState("");
  const disabled = !available || isBusy;

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    const trimmed = input.trim();
    if (!trimmed || disabled) return;
    const ok = await onAdd(trimmed);
    if (ok) {
      setInput("");
    }
  }

  return (
    <TechBracketBox className="bg-white p-4">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex items-start gap-2.5">
          <Radio aria-hidden="true" className="mt-0.5 h-4 w-4 shrink-0 text-cyan-700" />
          <div>
            <span className="font-mono-tech block text-[10px] tracking-[0.16em] text-[#5c6370] uppercase">
              Telethon Read-Only Listener
            </span>
            <h3 className="text-sm font-bold tracking-tight text-[#0b0c0f]">
              Watched Telegram Groups ({watchChats.length})
            </h3>
          </div>
        </div>

        <form onSubmit={(e) => void handleSubmit(e)} className="flex flex-wrap items-center gap-2">
          <label htmlFor="telethon-watch-chat-input" className="sr-only">
            Telegram group ID or @username
          </label>
          <input
            id="telethon-watch-chat-input"
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            disabled={disabled}
            placeholder="-1001234567890 or @group_name"
            className="font-mono-tech w-60 border border-[#dde1e7] bg-[#f8fafc] px-2.5 py-1.5 text-xs text-[#0b0c0f] placeholder:text-[#5c6370] focus:border-[#0b0c0f] focus:outline-none disabled:opacity-50"
          />
          <button
            type="submit"
            disabled={disabled || !input.trim()}
            className="font-mono-tech inline-flex cursor-pointer items-center gap-1 border border-[#0b0c0f] bg-[#0b0c0f] px-3 py-1.5 text-[11px] font-medium tracking-[0.12em] text-white uppercase transition-colors hover:bg-[#1e222b] disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]"
          >
            <Plus aria-hidden="true" className="h-3.5 w-3.5" />
            ADD GROUP
          </button>
        </form>
      </div>

      <div className="mt-3 flex flex-wrap gap-2 border-t border-[#dde1e7] pt-3">
        {watchChats.length === 0 ? (
          <span className="font-mono-tech text-xs text-[#5c6370]">
            No Telethon signal groups configured. Add a numeric chat ID or @username above.
          </span>
        ) : (
          watchChats.map((chat) => (
            <span
              key={chat}
              className="font-mono-tech inline-flex items-center gap-1.5 border border-[#dde1e7] bg-[#f4f5f7] px-2.5 py-1 text-xs text-[#0b0c0f]"
            >
              <span>{chat}</span>
              <button
                type="button"
                disabled={disabled}
                onClick={() => void onRemove(chat)}
                aria-label={`Remove ${chat}`}
                className="cursor-pointer text-[#5c6370] transition-colors hover:text-rose-700 disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]"
              >
                <X aria-hidden="true" className="h-3.5 w-3.5" />
              </button>
            </span>
          ))
        )}
      </div>
    </TechBracketBox>
  );
}
