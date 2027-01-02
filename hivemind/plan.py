"""OpenHive Pro plan ($15/month).

Pro unlocks Free-Time Mode, Website access, Coding-Abilities, Gaming-Abilities,
and Building abilities. The Free/Test tier keeps basic reading, team chat, and
swarm coordination working, and blocks Pro tools with a clear upgrade message.

This desktop build stores the selected plan locally on the PC (`plan_tier` in
config: "pro" or "test"). Card checkout is not wired into this open-source build.
"""

from __future__ import annotations

PRO_PRICE = "$15/month"
PRO_LABEL = "Pro ($15/month)"
TEST_LABEL = "Test (Free)"

PRO_INCLUDES = (
    "Free-Time Mode",
    "Website access",
    "Coding-Abilities",
    "Gaming-Abilities",
    "Building abilities",
)

PRO_CAPABILITY_DETAILS = {
    "Free-Time Mode": "Idle teammates pursue their own interests, explore, and create when nothing is assigned.",
    "Website access": "Search the web, fetch full page text, and open URLs in your browser (web_search, fetch_page, open_url).",
    "Coding-Abilities": "Write and run Python code and PowerShell automation scripts (run_python, run_powershell).",
    "Gaming-Abilities": "Control apps, windows, mouse, keyboard, clicks, scrolling, screenshots, OCR, and virtual desktops.",
    "Building abilities": "Create, write, append, organize, copy, move, and recycle files and folders to build real projects.",
}

WEBSITE_TOOLS = frozenset({"web_search", "fetch_page", "open_url"})
CODING_TOOLS = frozenset({"run_python", "run_powershell", "run_command"})
GAMING_TOOLS = frozenset({
    "open_app", "focus_window", "close_window", "move_resize_window",
    "minimize_window", "maximize_window", "click_element", "click_ui_element",
    "move_mouse", "click_at", "double_click", "press_keys", "type_text",
    "scroll", "click_text", "screenshot", "ocr_screen",
    "switch_virtual_desktop", "create_virtual_desktop", "close_virtual_desktop",
})
BUILDING_TOOLS = frozenset({
    "write_file", "append_file", "create_folder", "move_file", "copy_file", "delete_to_recycle",
})

_ABILITY_TITLE = {
    "website": "Website access",
    "coding": "Coding-Abilities",
    "gaming": "Gaming-Abilities",
    "building": "Building abilities",
    "free_time": "Free-Time Mode",
}


def is_pro(config) -> bool:
    return str(config.get("plan_tier", "pro")).strip().lower() == "pro"


def tier_from_label(label: str) -> str:
    return "pro" if "pro" in str(label).lower() else "test"


def label_for_tier(tier: str) -> str:
    return PRO_LABEL if str(tier).strip().lower() == "pro" else TEST_LABEL


def ability_for_tool(tool_name: str) -> str | None:
    if tool_name in WEBSITE_TOOLS:
        return "website"
    if tool_name in CODING_TOOLS:
        return "coding"
    if tool_name in GAMING_TOOLS:
        return "gaming"
    if tool_name in BUILDING_TOOLS:
        return "building"
    return None


def pro_block_message(ability: str) -> str:
    title = _ABILITY_TITLE.get(ability, "This")
    return (
        f"Action blocked: {title} is a Pro Mode feature ({PRO_PRICE}). "
        "Open the Plan button on the main window or Settings -> Swarm & Safety -> Plan and choose Pro ($15/month)."
    )


def blocked_ability(tool_name: str, config) -> str | None:
    """Return a user-facing block message, or None when the tool may run."""
    if is_pro(config):
        return None
    ability = ability_for_tool(tool_name)
    if ability is None:
        return None
    return pro_block_message(ability)
