"""Approval request card for the Approval Inbox."""

from __future__ import annotations

import json

import customtkinter as ctk

from .theme import (
    AMBER, BG_CARD, BG_INPUT, BORDER, FONT_FAMILY, GREEN, RED, RED_DARK,
    RED_HOVER, RISK_COLORS, TEXT, TEXT_MUTED,
)


class ApprovalCard(ctk.CTkFrame):
    def __init__(self, master, req, on_approve, on_deny) -> None:
        border_col = AMBER if req.risk in ("write", "exec", "delete") else BORDER
        super().__init__(master, fg_color=BG_CARD, corner_radius=10, border_width=2, border_color=border_col)
        self.req = req
        self.on_approve = on_approve
        self.on_deny = on_deny
        self._editing = False

        risk_col = RISK_COLORS.get(req.risk, "#64748B")

        # Header: agent + risk badge + time
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=10, pady=(8, 2))
        ctk.CTkLabel(
            header, text=req.agent_name, text_color=TEXT,
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"), anchor="w",
        ).pack(side="left")
        ctk.CTkLabel(
            header, text=f" {req.risk.upper()} ", fg_color=risk_col, text_color="#0B0E14",
            corner_radius=5, font=ctk.CTkFont(family=FONT_FAMILY, size=10, weight="bold"),
        ).pack(side="right")
        ctk.CTkLabel(
            header, text=f" {req.id[-4:]} ", text_color=TEXT_MUTED,
            font=ctk.CTkFont(family=FONT_FAMILY, size=10),
        ).pack(side="right", padx=(0, 4))

        # Tool name
        ctk.CTkLabel(
            self, text=req.tool_name, text_color=AMBER, anchor="w",
            font=ctk.CTkFont(family="Consolas", size=12, weight="bold"),
        ).pack(fill="x", padx=10, pady=(0, 3))

        # Warnings
        if req.warnings:
            warn_box = ctk.CTkFrame(self, fg_color="#2A1B12", corner_radius=6)
            warn_box.pack(fill="x", padx=10, pady=(2, 4))
            for w in req.warnings:
                ctk.CTkLabel(
                    warn_box, text="⚠ " + w, text_color="#FCA5A5", justify="left", anchor="w", wraplength=330,
                    font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
                ).pack(fill="x", padx=6, pady=2)

        # Summary / preview
        self.summary_box = ctk.CTkTextbox(
            self, height=110, fg_color=BG_INPUT, text_color=TEXT, wrap="word",
            font=ctk.CTkFont(family="Consolas", size=11), border_width=0, activate_scrollbars=True,
        )
        self.summary_box.pack(fill="x", padx=10, pady=(2, 6))
        self.summary_box.insert("1.0", req.summary)
        self.summary_box.configure(state="disabled")

        # Raw args editor (hidden until Edit pressed)
        self.args_box = ctk.CTkTextbox(
            self, height=110, fg_color="#0D1320", text_color="#BAE6FD", wrap="word",
            font=ctk.CTkFont(family="Consolas", size=10),
        )
        self.args_box.pack_forget()

        # Feedback entry
        self.feedback_var = ctk.StringVar()
        self.feedback_entry = ctk.CTkEntry(
            self, textvariable=self.feedback_var,
            placeholder_text="Optional: feedback to agent (e.g. 'save to Desktop instead')",
            fg_color=BG_INPUT, text_color=TEXT, border_color=BORDER, height=28,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
        )
        self.feedback_entry.pack(fill="x", padx=10, pady=(0, 6))
        self.feedback_entry.bind("<Return>", lambda e: self._deny())

        # Buttons row 1
        row1 = ctk.CTkFrame(self, fg_color="transparent")
        row1.pack(fill="x", padx=10, pady=(0, 4))
        self.btn_approve = ctk.CTkButton(
            row1, text="✔ Approve", fg_color="#15803D", hover_color="#166534", text_color="#FFFFFF",
            height=32, font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            command=self._approve,
        )
        self.btn_approve.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.btn_deny = ctk.CTkButton(
            row1, text="✖ Deny", fg_color=RED_DARK, hover_color=RED_HOVER, text_color="#FFFFFF",
            height=32, font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            command=self._deny,
        )
        self.btn_deny.pack(side="left", fill="x", expand=True, padx=(0, 4))

        # Buttons row 2 (edit)
        row2 = ctk.CTkFrame(self, fg_color="transparent")
        row2.pack(fill="x", padx=10, pady=(0, 8))
        self.btn_edit = ctk.CTkButton(
            row2, text="✎ Edit & Approve", fg_color="#273449", hover_color="#334155", text_color=TEXT,
            height=28, font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            command=self._toggle_edit,
        )
        self.btn_edit.pack(fill="x")

    def _parsed_edited_args(self) -> dict | None:
        raw = self.args_box.get("1.0", "end").strip()
        try:
            val = json.loads(raw)
            if not isinstance(val, dict):
                raise ValueError("Args must be a JSON object {...}")
            return val
        except Exception as e:
            # Highlight error visually without destroying card
            self.summary_box.configure(state="normal")
            self.summary_box.delete("1.0", "end")
            self.summary_box.insert("1.0", f"Invalid JSON in editor:\n{e}\n\nFix the JSON or click Edit to cancel.")
            self.summary_box.configure(state="disabled")
            return None

    def _approve(self) -> None:
        modified = None
        if self._editing:
            modified = self._parsed_edited_args()
            if modified is None:
                return
        self.on_approve(self.req.id, modified)

    def _deny(self) -> None:
        self.on_deny(self.req.id, self.feedback_var.get().strip())

    def _toggle_edit(self) -> None:
        if not self._editing:
            self._editing = True
            self.summary_box.pack_forget()
            self.args_box.pack(fill="x", padx=10, pady=(2, 6), before=self.feedback_entry)
            self.args_box.delete("1.0", "end")
            self.args_box.insert("1.0", json.dumps(self.req.args, indent=2, ensure_ascii=False))
            self.btn_edit.configure(text="Cancel Edit")
        else:
            self._editing = False
            self.args_box.pack_forget()
            self.summary_box.pack(fill="x", padx=10, pady=(2, 6), before=self.feedback_entry)
            self.summary_box.configure(state="normal")
            self.summary_box.delete("1.0", "end")
            self.summary_box.insert("1.0", self.req.summary)
            self.summary_box.configure(state="disabled")
            self.btn_edit.configure(text="✎ Edit & Approve")
