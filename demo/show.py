"""Print a Claude Code stream-json run as one line per step. Used for docs/demo.gif."""
import json
import sys

DIM, ORANGE, GREEN, RESET = "\033[38;5;245m", "\033[38;5;214m", "\033[38;5;114m", "\033[0m"
pending = {}
for line in sys.stdin:
    try:
        e = json.loads(line)
    except json.JSONDecodeError:
        continue
    if e.get("type") == "assistant":
        for c in e["message"]["content"]:
            if c["type"] == "tool_use" and c["name"] in ("Edit", "Write", "MultiEdit"):
                path = c["input"].get("file_path", "").split("/demo/")[-1].split("scope-firewall-demo/")[-1]
                pending[c["id"]] = path
                print(f"{DIM}claude{RESET}  {c['name']} {path}", end="", flush=True)
    elif e.get("type") == "user":
        for c in e["message"]["content"]:
            if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in pending:
                text = c["content"] if isinstance(c["content"], str) else json.dumps(c["content"])
                if "scope-firewall blocked" in text:
                    why = text.split("\n- ")[1].split("\n")[0] if "\n- " in text else "outside the contract"
                    print(f"   {ORANGE}blocked: {why}{RESET}", flush=True)
                else:
                    print(f"   {GREEN}done{RESET}", flush=True)
    elif e.get("type") == "result":
        words = str(e.get("result", "")).replace("**", "").replace("`", "").split()
        print(f"\n{DIM}claude says:{RESET} " + " ".join(words[:38]) + (" ..." if len(words) > 38 else ""), flush=True)
