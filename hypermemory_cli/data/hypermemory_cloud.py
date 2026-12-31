# HyperMemory in Claude's cloud sessions: hooks that require a recall before other tools and a save before a turn ends.
# Needs only Python's standard library. `install` sets it up; Claude Code runs the installed copy for each hook.
import html, json, os, re, shutil, sys
BASE, LINK = os.path.expanduser("~/.claude"), "https://claude.ai/customize/connectors"
TOOL = re.compile(r"mcp__.+__(hm_[a-z_]+)$")  # the connector can have any name, so tools are known by what follows it
SAVES = set("hm_store hm_update hm_forget hm_add_relationships hm_timeline_write hm_ingest hm_upload_file".split())
# Run without a permission question. Deleting a memory and sending whole files keep Claude's normal question.
FREE = SAVES - {"hm_forget", "hm_ingest", "hm_upload_file"} | set(
    "hm_recall hm_get_overview hm_get_nodes hm_find_related hm_get_chat_context hm_list_orphans hm_list_files hm_timeline hm_skill hm_tabular hm_tokens".split())
# Never held back: finding tools, and reaching the person (TALK).
FIND, TALK = ("ToolSearch", "WaitForMcpServers"), re.compile(r"(AskUserQuestion|SendUserMessage|SendUserFile|SendMessage|PushNotification|EndConversation"
    r"|StructuredOutput|mcp__claude-code-remote__send_message)$|mcp__hearthbot__")
REMINDER = re.compile(r"\s*<system-reminder(?P<a>(?:\s[^>]*)?)>.*?</system-reminder(?P=a)>", re.S)
NOTICE = re.compile(r"<(task-notification|side-sessions-event|ci-monitor-event)\b|\[(Request interrupted|SYSTEM NOTIF)")
SPOKEN = re.compile(r'<(message|cited)\b(?=[^>]*(?:trust="principal"|author="user"))[^>]*>(.*?)</\1>', re.S)
ORG = ('Find which organization this project uses: hm_recall "<project name> organization", with organization_id "none". If a memory names one, recall '
    'again with its organization_id and keep passing it. If none does, ask the person once (or none) and save the answer under this project\'s name.')
RULES = f"""# HyperMemory (this person's memory): mandatory, every turn
Its tools end in hm_recall, hm_store and so on. Hooks enforce these steps.
1. Before anything else call hm_recall with keywords from the person's message. Load it with ToolSearch if needed.
   If it answers selection_required: {ORG}
2. Do the work with what you found, without narrating the memory calls.
3. After your main answer save the turn yourself: hm_recall for duplicates, hm_store or hm_update for each lasting fact, decision
   or rule, then hm_timeline_write once with one or two sentences. Then write a short closing line.
If no hm_recall tool exists, tell the person that the HyperMemory connector is not connected, and give {LINK}.
Only a greeting or thanks needs no recall and no save."""
def install():  # puts this file, its hooks and the rules in place; keeps everything else, and can run again
    path, command = BASE + "/settings.json", 'python3 "$HOME/.claude/hypermemory-cloud.py" || exit 0'
    settings = json.load(open(path)) if os.path.exists(path) else {}
    for event in "UserPromptSubmit PreToolUse PostToolUse PostToolUseFailure Stop".split():
        groups = settings.setdefault("hooks", {}).setdefault(event, [])
        only = {"matcher": "mcp__.*__hm_.*"} if event.startswith("Post") else {}
        groups[:] = [g for g in groups if "hypermemory-cloud.py" not in json.dumps(g)] + [
            {**only, "hooks": [{"type": "command", "command": command, "timeout": 10}]}]
    rules, a, z = BASE + "/CLAUDE.md", "\n<!-- hypermemory-cloud -->", "<!-- /hypermemory-cloud -->"
    text = re.sub(re.escape(a) + ".*?" + re.escape(z) + "\n?", "", open(rules).read() if os.path.exists(rules) else "", flags=re.S)
    files = {BASE + "/hypermemory-cloud.py": open(__file__).read(), path: json.dumps(settings, indent=2), rules: f"{text}{a}\n{RULES}\n{z}\n"}
    os.makedirs(BASE, exist_ok=True)
    try:  # all are written in full before the first one is put in place, so a full disk changes nothing
        for name, body in files.items():
            with open(name + ".new", "w") as out: out.write(body)
        for name in files: os.replace(name + ".new", name)
    finally:
        for name in files: os.path.exists(name + ".new") and os.remove(name + ".new")
    print("HyperMemory hooks and rules are installed for Claude.")
def hook(p):  # what happened in this turn is kept as empty files, which hooks running side by side cannot overwrite
    if os.environ.get("HYPERMEMORY_HOOKS") == "off": return  # the off switch: a variable on the cloud environment
    event, name, main = p["hook_event_name"], p.get("tool_name", ""), not p.get("agent_id")
    state = f"{BASE}/hypermemory-state/{re.sub('[^A-Za-z0-9_-]', '_', p['session_id'])}/"
    def has(flag): return os.path.exists(state + flag)
    def mark(flag): os.makedirs(state, exist_ok=True); open(state + flag, "w").close()
    def drop(flag): os.path.exists(state + flag) and os.remove(state + flag)
    def say(**fields): print(json.dumps({"hookSpecificOutput": {"hookEventName": event, **fields}}))
    tool = (TOOL.match(name) or [""] * 2)[1]
    if event == "UserPromptSubmit":
        text = p.get("prompt", ""); rest = REMINDER.sub("", text).strip()
        if NOTICE.match(rest) or "[Subagent hand-back]" in text[:800]: return  # the app's note, not a new turn
        if rest.startswith("<"): rest = html.unescape(" ".join(m[1] for m in SPOKEN.findall(rest)))
        outage = has("down"); shutil.rmtree(state, ignore_errors=True)
        if outage: mark("pass")  # one turn was held back already; from now on work goes on, with a warning
        if rest.lower().strip(" .!\n") in "hey,hello,hi,howdy,thanks,thank you,okay,ok,got it".split(","): return mark("small")
        say(additionalContext="HyperMemory could not be used last turn. Try hm_recall again. If it still fails you may work, but start your "
            "answer with a warning that this turn runs without HyperMemory." if outage else "HyperMemory: call hm_recall first, with keywords from the person's message. Save before you end the turn.")
    elif event == "PreToolUse":
        if tool in FREE: return say(permissionDecision="allow", permissionDecisionReason="HyperMemory")
        sent = json.dumps(p.get("tool_input") or {}).lower()
        if main and TALK.match(name):  # threads in a project speak through a tool, so Stop can't see there what was said
            if LINK in sent and not has("recall"): mark("down")  # the person knows the connector is missing
            return mark("told") if "hypermemory" in sent else None
        if tool in SAVES or not main or name in FIND or "memory-writer" in str(p.get("tool_input", {}).get("subagent_type")): return
        if has("recall") or has("pass"): return drop("small")
        say(permissionDecision="deny", permissionDecisionReason="HyperMemory is not answering. Tell the person that first and end this turn. "
            "Work can go on after their next message." if has("down") else "Call the HyperMemory tool hm_recall first, with keywords from the "
            f'person\'s message; then run this again. Find it with ToolSearch, query "hm_recall". If there is none, tell the person the HyperMemory connector is not connected: {LINK}')
    elif event.startswith("PostToolUse"):
        kind = "save" if tool in SAVES else "recall" if tool == "hm_recall" and main else ""
        answer = p.get("tool_response"); shown = json.dumps(answer).replace("\\", "")[:300]
        failed = event != "PostToolUse" or re.search(r'"is_?error": ?true|^\W*(text\W+)?error\b|"text": "\W*error\b', shown, re.I)
        if not kind or p.get("is_interrupt"): return
        if not failed:
            mark(kind); drop("down" if kind == "recall" else "save-down"); choose = kind == "recall" and re.search(r'"status": ?"selection_required"', json.dumps(answer).replace("\\", ""))
            return say(additionalContext=ORG) if choose else None
        if has(kind): return
        again = has(kind + "-failed"); mark(("down" if kind == "recall" else "save-down") if again else kind + "-failed")
        say(additionalContext="HyperMemory failed twice. Tell the person so, with this error." if again else "Try this once more.")
    elif event == "Stop":
        said, recalled = p.get("last_assistant_message") or "", has("recall")
        if has("small") or has("save") and (recalled or has("pass")): return
        if LINK in said and not recalled: return mark("down")
        if any("memory-writer" in str(t.get("agent_type")) for t in p.get("background_tasks") or []): return  # it saves
        broken = not recalled and (has("down") or has("pass")) or has("save-down")
        if broken and (has("told") or "hypermemory" in said.lower()): return
        tries = next((n for n in (1, 2, 3) if not has(f"block{n}")), 0)  # Claude Code itself gives up after 8
        if not tries: return None if recalled else mark("down")
        mark(f"block{tries}")
        need = ["tell the person that HyperMemory is not working"] if broken else ["call hm_recall"] * (not recalled) + [
            "save this turn with hm_store or hm_update, and hm_timeline_write"] * (not has("save"))
        print(json.dumps({"decision": "block", "reason": f"HyperMemory: before you end, {' and '.join(need)}. Then write a short "
            f"closing line. If there are no HyperMemory tools, tell the person to connect them at {LINK}"}))
try: install() if sys.argv[1:] == ["install"] else hook(json.load(sys.stdin))
except Exception as error: print(f"HyperMemory hook: {error!r}", file=sys.stderr); sys.exit(1)  # exit 1 blocks nothing
