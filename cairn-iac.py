#!/usr/bin/env python3
"""cairn-iac: one HTML page showing what an OpenTofu + Ansible repo builds.

For each machine: what Tofu creates (CPU, memory, disk, IP, the HCL block),
its guest firewall, and the Ansible roles it receives (with their task names).

    python3 cairn-iac.py -c cairn-iac.json -o iac.html      # static page
    python3 cairn-iac.py -c server.json --serve             # page + edits, Git commit and push
    python3 cairn-iac.py -c cairn-iac.json --check [--json] # drift list, exit 1 on a warning (CI)
    python3 cairn-iac.py -c cairn-iac.json --json           # the whole model as JSON, for other tools

Needs Python 3.9+ (and the tz database for the Calendar view: Debian tzdata, Alpine tzdata) and PyYAML (Debian: python3-yaml); the server also needs git
(and ssh for an ssh:// remote). Never runs tofu or ansible.
"""
import argparse, base64, difflib, hmac, http.server, ipaddress, json, os, pathlib, re, shutil, ssl, subprocess, sys, tempfile, threading, time, urllib.parse, urllib.request

try:
    import yaml
except ImportError:
    sys.exit("cairn-iac: PyYAML is required (Debian: apt install python3-yaml, else pip install pyyaml)")

HERE = pathlib.Path(__file__).resolve().parent


def bare_groups(cfg):
    """The inventory groups of physical machines: bare_metal_group is one group name or a list of them."""
    g = cfg["bare_metal_group"]
    return [g] if isinstance(g, str) else [x for x in g if isinstance(x, str)]


def bare_hosts(cfg, groups):
    """The hosts of those groups, each once, in group order."""
    return list(dict.fromkeys(h for g in bare_groups(cfg) for h in groups.get(g, [])))


DEFAULTS = {
    "repo": ".", "title": "Cairn IaC", "subtitle": "", "lang": "",
    "tofu_dir": "tofu", "inventory": "ansible/inventory/hosts.yml",
    "playbooks": "ansible/playbooks", "roles": "ansible/roles",
    "node_group": "proxmox_nodes", "bare_metal_group": "bare_metal",
    # links: {name, view, edit, commit}, URL templates of the Git web UI ({file}, {line}; {sha} for commit).
    "generic_playbooks": [], "note": None, "links": {},
    # Roles every inventory machine must get (drift view and --check); empty: not checked.
    "required_roles": [],
    # What each Proxmox node can give its guests: {node: {cores, memory (GiB), disk (GB)}}; empty: sums only.
    "node_capacity": {},
    # vCPU a node may hand out per declared core (CPU time is shared; memory and disk are not): 4 = up to 4 vCPU per core.
    "vcpu_ratio": 1,
    # Drift findings known and kept on purpose: {finding id: reason}. Still listed, greyed; --check does not fail on them.
    "accepted_findings": {},
    # A JSON file in the repository whose REPO_KEYS win over these settings, so CI (--check) and the page read the
    # same values; with it, accepting a finding is a commit (pull request) like any edit. Empty: settings only.
    "repo_settings": ".cairn-iac.json",
    # A repo-relative Markdown file whose table lists the hosts (a README, a CLAUDE.md): an inventory host missing
    # from its table rows is a drift finding. Empty: not checked.
    "host_table": "",
    # Every inventory machine must say what it is for: its Tofu description, or a `description` host variable.
    "require_description": False,
    # The repository's Renovate config: the Updates view shows and edits which update types merge themselves. Empty: no view.
    "renovate_file": "renovate.json",
    # Calendar view: a repo-relative YAML file of schedules set outside the roles and playbooks (a hypervisor backup job,
    # a CI cron, the distribution's own timers) and facts about the others (target, duration, category). Empty: roles only.
    "schedules_file": "",
    # The zone each host's clock runs in (a time without a zone in a timer or a cron line is in it): by host, then by group,
    # in this order, else "default". display_timezone: the zone the Calendar shows times in (summer time handled).
    "timezones": {"default": "UTC"}, "display_timezone": "UTC",
    "workflow": {},
    # Server only: where new guest firewall rules go in a firewall module.
    "firewall_lists": {"in": "inbound_rules", "out": "outbound_rules"},
    # mode: push (to the branch), branch (a new branch per edit, to open a pull request from),
    # agit (Forgejo/Gitea AGit: refs/for/<branch> opens the pull request itself).
    # depth: commits kept by the server's clone, as far back as a machine's history goes.
    "git": {"url": "", "branch": "main", "push": True, "mode": "push", "name": "Cairn IaC", "email": "cairn-iac@localhost", "commit_prefix": "",
            "depth": 200},
}
# Keys the Settings page edits (stored in <data_dir>/settings.json, seeded once from the config).
SETTINGS = [k for k in DEFAULTS if k != "repo"]
SERVER = {
    "listen": "127.0.0.1:8080", "data_dir": "data", "read_only": False,
    # SSH private key for the Git remote (its .pub beside it); empty: one is generated in data_dir.
    "ssh_key": "",
    # Behind an authenticating proxy: requests from these addresses only, user from user_header.
    # Empty: requests from this machine only (loopback), user "local".
    "trusted_proxies": [], "user_header": "Remote-User", "groups_header": "Remote-Groups",
    "name_header": "Remote-Name", "email_header": "Remote-Email", "require_groups": [],
    # File holding a token (32 characters min.) that opens GET /api/summary to dashboards; empty: closed.
    "summary_token_file": "",
    # Same for GET /api/export (the --json model) to read-only aggregators (Cairn Map); empty: closed.
    "export_token_file": "",
    # Forgejo/Gitea API (https://host/api/v1), owner/repo and a read token file: the Updates view lists the open Renovate
    # pull requests with their CI state. ca_file: a CA bundle for the API's certificate (empty: the system's).
    "forge_api": "", "forge_repo": "", "forge_token_file": "", "forge_ca_file": "",
    # A JSON file saying where each guest runs now, kept fresh by you (a timer): Proxmox's own list
    # (`pvesh get /cluster/resources --type vm --output-format json`) or {guest id: node}. It wins over Tofu's node_name,
    # which HA and migrations leave behind. Empty, missing or unreadable: the declared nodes.
    "guest_nodes_file": "",
    # A JSON file of the real timers, kept fresh by you (a timer): {"collected": epoch seconds, "hosts": {host: the output of
    # `systemctl list-timers --all -o json`, or {"error": ...}}, "backup": `pvesh get /cluster/backup` JSON or null}. The
    # Calendar shows the real next and last runs; Drift lists what runs undescribed and the other way round. Empty: off.
    "live_schedules_file": "",
}
VM_RESOURCES = ("proxmox_virtual_environment_vm", "proxmox_virtual_environment_container")
FW_RESOURCE = "proxmox_virtual_environment_firewall_rules"
FW_OPTIONS = "proxmox_virtual_environment_firewall_options"


def key(name):
    """Inventory host names and Tofu names compared case- and _/- insensitively."""
    return name.lower().replace("_", "-")


def blocks(text):
    """Top-level HCL blocks: (kind, label1, label2), first line number, body."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = re.match(r'^(module|resource) "([^"]+)"(?: "([^"]+)")? *\{', lines[i])
        if m:
            start = i
            while i < len(lines) and lines[i] != "}":
                i += 1
            yield m.groups(), start + 1, "\n".join(lines[start:i + 1])
        i += 1


def val(body, k):
    m = re.search(rf'^\s*{k}\s*=\s*"?([^"\n]+?)"?\s*$', body, re.M)
    return m.group(1) if m else None


def kv(text, k):
    m = re.search(rf'\b{k}\s*=\s*"([^"]*)"', text)
    return m.group(1) if m else None


def is_firewall(kind, a, body):
    # A firewall module with no rules of its own (base rules only) is still a firewall, not a machine.
    return (kind == "resource" and a == FW_RESOURCE) or (kind == "module" and bool(
        re.search(r'^  \w+_rules\s*=\s*\[', body, re.M) or re.search(r'^  source\s*=\s*"[^"]*firewall[^"]*"', body, re.M)))


def fw_rules(body):
    """Guest firewall rules of a block, in order: (direction, start, end) of each rule's text in body.
    Provider resource: `rule { … }` blocks. Module: `{ … }` objects of `*_rules = [ … ]` lists."""
    if body.startswith(f'resource "{FW_RESOURCE}"'):
        return [(kv(m.group(), "type") or "in", m.start(), m.end()) for m in re.finditer(r'^  rule \{.*?\n  \}', body, re.S | re.M)]
    out = []
    for sec in re.finditer(r'^  (\w+_rules)\s*=\s*\[(.*?)^  \]', body, re.S | re.M):
        d = "out" if re.search(r"egress|outbound|out_", sec.group(1)) else "in"
        out += [(d, sec.start(2) + r.start(), sec.start(2) + r.end()) for r in re.finditer(r'\{(.*?)\}', sec.group(2), re.S)]
    return out


def fw_state(body):
    """Guest firewall options written at the top of a block: enabled (True/False, None if not literal), policies."""
    m = re.search(r'^  enabled\s*=\s*(true|false)\s*(#.*)?$', body, re.M)
    pol = lambda d: (re.search(rf'^  {d}_policy\s*=\s*"(\w+)"', body, re.M) or [None, None])[1]
    return {"enabled": m.group(1) == "true" if m else None, "input_policy": pol("input"), "output_policy": pol("output")}


RULE_KEYS = ("proto", "dport", "source", "dest", "macro", "comment")


def module_rules(src_dir, repo, call):
    """Rules written in a local firewall module itself (applied to every machine using it). A var. value is taken
    from the module call (a literal top-level argument), else from the variable's literal default; a rule with any
    other reference (local., each., a var. without literal value) is skipped."""
    texts = [(tf.relative_to(repo).as_posix(), tf.read_text(encoding="utf-8")) for tf in sorted(src_dir.glob("*.tf"))] if src_dir.is_dir() else []
    var = {m.group(1): kv(m.group(2), "default") for _, text in texts
           for m in re.finditer(r'^variable "(\w+)" \{(.*?)^\}', text, re.S | re.M)}
    var = {k: (re.search(rf'^  {k}\s*=\s*"([^"]*)"', call, re.M) or [None, v])[1] for k, v in var.items()}
    out = []
    for rel, text in texts:
        for (kind, a, _), line, body in blocks(text):
            if kind == "resource" and a == FW_RESOURCE:
                for d, s, e in fw_rules(body):
                    r = re.sub(r'=(\s*)var\.(\w+)\b', lambda m: f'={m[1]}"{var[m[2]]}"' if var.get(m[2]) is not None else m[0], body[s:e])
                    if not re.search(r'=\s*[a-z_]+\.', r):
                        out.append({"dir": d, "at": [rel, line, None], "line": line + body[:s].count("\n"),
                                    **{k: kv(r, k) for k in RULE_KEYS}})
    return out


def read_tofu(tofu_dir, repo):
    # Only *.tf at the top of tofu_dir: never a state (*.tfstate, may hold secrets) nor a saved plan.
    machines, firewalls, options = [], {}, {}
    for tf in sorted(tofu_dir.glob("*.tf")):
        rel = tf.relative_to(repo).as_posix()
        for (kind, a, b), line, body in blocks(tf.read_text(encoding="utf-8")):
            cid = val(body, "container_id") or val(body, "vm_id")
            if kind == "resource" and a == FW_OPTIONS and cid:
                options[cid] = {**fw_state(body), "options": [rel, line]}
                continue
            if is_firewall(kind, a, body) and cid:
                label = b if kind == "resource" else a
                fw = firewalls.setdefault(cid, {"name": re.sub(r"^(firewall|fw)_", "", label), "node": val(body, "node_name"),
                                                "file": rel, "line": line, "rules": [], "module": kind == "module",
                                                "enabled": None, "input_policy": None, "output_policy": None, "options": None, "common": []})
                if kind == "module":  # a firewall module may take its options as arguments
                    fw.update({k: v for k, v in fw_state(body).items() if v is not None}, options=[rel, line])
                    src = val(body, "source") or ""
                    if src.startswith(("./", "../")):
                        mdir = (tofu_dir / src).resolve()
                        fw["common"] = module_rules(mdir, repo.resolve(), body) if repo.resolve() in mdir.parents else []
                fw["rules"] += [{"dir": d, "at": [rel, line, i], "line": line + body[:s].count("\n"), **{k: kv(body[s:e], k) for k in RULE_KEYS}}
                                for i, (d, s, e) in enumerate(fw_rules(body))]
                continue
            # Machines: the provider's VM/container resources, or any module given a vm_id.
            if (kind == "resource" and a in VM_RESOURCES) or (kind == "module" and val(body, "vm_id")):
                name = val(body, "hostname") or val(body, "name") or (b or a)
                machines.append({
                    "name": name, "kind": "LXC" if (kind == "module" or a.endswith("container")) else "VM",
                    "address": f"module.{a}" if kind == "module" else f"{a}.{b}",
                    "node": val(body, "node_name"), "id": num(val(body, "vm_id")) or None,
                    "cores": val(body, "cores"), "memory": val(body, "memory") or val(body, "dedicated"),
                    "disk": val(body, "disk_size") or val(body, "size"),
                    "ip": ((val(body, "ip_address") or val(body, "address") or "").split("/")[0]),
                    "description": val(body, "description") or "", "file": rel, "line": line, "code": body,
                })
    for cid, o in options.items():
        if cid in firewalls:
            firewalls[cid].update(o)
    return machines, firewalls


def read_inventory(text):
    """groups (all hosts, children included), direct (hosts listed in the group itself), ips."""
    inv = yaml.safe_load(text) or {}
    children = (inv.get("all") or inv).get("children") or {}
    groups, direct, ips = {}, {}, {}

    def walk(name, d):
        d = d or {}
        hosts = list((d.get("hosts") or {}).keys())
        direct[name] = sorted(hosts)
        for h, v in (d.get("hosts") or {}).items():
            if v and "ansible_host" in v:
                ips[h] = v["ansible_host"]
            ips.setdefault(h, "")
        for c, cd in (d.get("children") or {}).items():
            hosts += walk(c, cd)
        groups[name] = sorted(set(hosts))
        return hosts

    for g, d in children.items():
        walk(g, d)
    for h, v in ((inv.get("all") or {}).get("hosts") or {}).items():
        ips.setdefault(h, (v or {}).get("ansible_host", ""))
    return groups, direct, ips


def read_descriptions(text, var="description"):
    """{host: its `description` host variable} from the inventory, what the machine is for (or another variable)."""
    out = {}

    def walk(d):
        d = d or {}
        for h, v in (d.get("hosts") or {}).items():
            if isinstance(v, dict) and str(v.get(var) or "").strip():
                out[h] = str(v[var]).strip()
        for cd in (d.get("children") or {}).values():
            walk(cd)

    walk((yaml.safe_load(text) or {}).get("all") or {})
    return out


def table_hosts(text):
    """Words of the Markdown table rows of a file, lower-cased: the names a host table lists."""
    return {w.lower() for l in text.splitlines() if l.lstrip().startswith("|") for w in re.findall(r"[A-Za-z0-9_.-]+", l)}


HOST_TABLE_MARKS = ("<!-- hosts:begin -->", "<!-- hosts:end -->")
HOST_TABLE_WORDS = {"en": ("| Name | IP | Where | Role | Access |", "Proxmox node", "bare metal", "guest"),
                    "fr": ("| Nom | IP | Où | Rôle | Accès |", "nœud Proxmox", "physique", "invité")}


def host_table(machines, nodes, bare, access, lang):
    """The lines of the host table: one row per inventory host, nodes, bare metal, then guests by IP. Role = description;
    where = Tofu's kind and id (not the node: HA moves guests); access = the `access` host variable (default SSH)."""
    head, w_node, w_bare, w_guest = HOST_TABLE_WORDS.get(lang) or HOST_TABLE_WORDS["en"]
    nodes, bare = set(nodes), set(bare)
    cell = lambda s: str(s).replace("|", "\\|")  # noqa: E731
    rows = []
    for m in machines:
        h, t = m["host"], m["tofu"]
        if not h:
            continue  # not in the inventory (firewall only, test VM): not listed
        where = w_node if h in nodes else w_bare if h in bare else f"{t['kind'] if t else w_guest} {m['id'] if m['id'] is not None else '?'}"
        ip = ip_or_none(m["ip"]) or ipaddress.ip_address("255.255.255.255")
        rows.append(((0 if h in nodes else 1 if h in bare else 2, ip),
                     f"| {m['name'].upper()} | {m['ip']} | {where} | {cell(m['description'] or '?')} | {cell(access.get(h, 'SSH'))} |"))
    return [head, "|---|---|---|---|---|", *(r for _, r in sorted(rows))]


def put_host_table(text, lines):
    """The text with the table rows between the hosts:begin/end markers replaced by these lines, other lines there
    (comments) kept; None when the markers are missing."""
    b, e = HOST_TABLE_MARKS
    i = text.find(b)
    j = text.find(e, i + len(b)) if i >= 0 else -1
    if j < 0:
        return None
    inner = text[i + len(b):j].split("\n")
    rest = [l for l in inner if not l.lstrip().startswith("|")]
    at = next((n for n, l in enumerate(inner) if l.lstrip().startswith("|")), len(rest) - (rest[-1] == ""))
    return text[:i + len(b)] + "\n".join(rest[:at] + list(lines) + rest[at:]) + text[j:]


def resolve_hosts(pattern, groups, allhosts):
    """The hosts an Ansible pattern names: groups and hosts joined, then "!x" taken out (1.13.0).
    ponytail: "&group" intersections are skipped, not applied."""
    out, minus = set(), set()
    for p in re.split(r"[,:]", str(pattern or "")):
        p = p.strip()
        if not p or p[0] == "&":
            continue
        dest, p = (minus, p[1:]) if p[0] == "!" else (out, p)
        dest |= set(allhosts) if p in ("all", "*") else set(groups.get(p, [p]))
    return sorted(out - minus)


def read_ansible(cfg, repo):
    groups, direct, ips = read_inventory((repo / cfg["inventory"]).read_text(encoding="utf-8"))
    allhosts = sorted(ips)
    resolve = lambda pattern: resolve_hosts(pattern, groups, allhosts)

    roles = {}
    roles_dir = repo / cfg["roles"]
    for d in sorted(p for p in roles_dir.iterdir() if p.is_dir()) if roles_dir.exists() else []:
        tasks, includes = [], []
        for tf in sorted((d / "tasks").glob("*.yml")):
            text = tf.read_text(encoding="utf-8")
            tasks += re.findall(r'^- name: (.+)$', text, re.M)
            try:
                includes += role_refs(yaml.safe_load(text))
            except yaml.YAMLError:
                pass
        try:
            meta = yaml.safe_load((d / "meta/main.yml").read_text(encoding="utf-8")) if (d / "meta/main.yml").is_file() else {}
            includes += [r if isinstance(r, str) else r.get("role") or r.get("name") for r in (meta or {}).get("dependencies") or []]
        except yaml.YAMLError:
            pass
        about = ""
        main = d / "tasks/main.yml"
        if main.exists():
            head = []
            for l in main.read_text(encoding="utf-8").splitlines():
                if l.startswith("#"):
                    head.append(l.lstrip("# "))
                elif l.strip() and l.strip() != "---":
                    break
            about = "\n".join(head[:8])
        templates = sorted(p.name for p in (d / "templates").glob("*")) if (d / "templates").exists() else []
        roles[d.name] = {"tasks": tasks, "about": about, "templates": templates,
                         "includes": sorted({r for r in includes if isinstance(r, str) and r != d.name and "{" not in r})}

    def expand(rs):
        """The play's roles, then the roles they include (tasks or meta dependencies), each once."""
        out, todo = [], list(rs)
        while todo:
            r = todo.pop(0)
            if r not in out:
                out.append(r)
                todo += roles.get(r, {}).get("includes", [])
        return out

    playbooks = {}
    for f in sorted((repo / cfg["playbooks"]).glob("*.yml")):
        try:
            plays = yaml.safe_load(f.read_text(encoding="utf-8")) or []
        except yaml.YAMLError as e:
            print(f"cairn-iac: skipped {f.name}: {e}", file=sys.stderr)
            continue
        items = []
        for p in plays if isinstance(plays, list) else []:
            if not isinstance(p, dict) or "hosts" not in p:
                continue
            own = [r if isinstance(r, str) else r.get("role") or r.get("name") for r in p.get("roles") or []]
            own += role_refs((p.get("pre_tasks") or []) + (p.get("tasks") or []) + (p.get("post_tasks") or []))
            own = [r for r in own if isinstance(r, str) and "{" not in r]
            items.append({"hosts": resolve(p["hosts"]), "roles": expand(own)})
        playbooks[f.stem] = items
    return groups, direct, ips, playbooks, roles


def role_refs(tasks):
    """Role names of include_role / import_role in a task list, blocks included."""
    out = []
    for t in tasks if isinstance(tasks, list) else []:
        if not isinstance(t, dict):
            continue
        for k in ("include_role", "import_role", "ansible.builtin.include_role", "ansible.builtin.import_role"):
            if isinstance(t.get(k), dict) and t[k].get("name"):
                out.append(t[k]["name"])
        for k in ("block", "rescue", "always"):
            out += role_refs(t.get(k))
    return out


def git_rev(repo):
    try:
        return subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%h %cs"],
                              capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def ip_or_none(s):
    try:
        return ipaddress.ip_address(str(s or "").strip())
    except ValueError:
        return None


def nets(addr):
    """Networks of a rule address ("10.0.0.2", "10.0.0.0/24", "a,b"); None: anywhere. Aliases, ipsets: skipped."""
    out = []
    for p in str(addr or "").split(","):
        try:
            out.append(ipaddress.ip_network(p.strip(), strict=False))
        except ValueError:
            pass
    return None if not str(addr or "").strip() or any(n.prefixlen == 0 for n in out) else out


def port_ranges(s):
    """dport "22", "1514,1515", "137:138" as [(lo, hi)]; None: any port (or not literal)."""
    if not s or not re.fullmatch(r"\d+([:-]\d+)?(,\d+([:-]\d+)?)*", s.replace(" ", "")):
        return None
    return [tuple(int(x) for x in (p.replace("-", ":").split(":") * 2)[:2]) for p in s.replace(" ", "").split(",")]


def same_traffic(a, b):
    """Could two rules let the same packets through? Unknown protocol or port (a macro) counts as any."""
    if a.get("proto") and b.get("proto") and a["proto"] != b["proto"]:
        return False
    pa, pb = port_ranges(a.get("dport")), port_ranges(b.get("dport"))
    return pa is None or pb is None or any(x[0] <= y[1] and y[0] <= x[1] for x in pa for y in pb)


def flows(machines, firewalls, ips):
    """One flow per guest firewall rule: src and dst endpoints {k: machine key (one machine), a: address as
    written ("" = anywhere), n: machine keys it covers, wide: a network, not single addresses}."""
    where = {}  # address -> machine key, Tofu first
    for k, ip in [(key(m["name"]), m["ip"]) for m in machines] + [(key(h), ip) for h, ip in ips.items()]:
        if ip_or_none(ip):
            where.setdefault(ip_or_none(ip), k)
    by_id = {str(m["id"]): m for m in machines if m["id"]}
    out = []
    for cid, fw in sorted(firewalls.items()):
        own = key(by_id[cid]["name"]) if cid in by_id else key(fw["name"])
        me = {"k": own, "a": "", "n": [own], "wide": False}
        for common, r in [(False, r) for r in fw["rules"]] + [(True, r) for r in fw["common"]]:
            addr = r["dest"] if r["dir"] == "out" else r["source"]
            ns = nets(addr)
            n = sorted({k for ip, k in where.items() for net in ns or [] if ip in net})
            single = bool(ns) and all(net.num_addresses == 1 for net in ns)
            peer = {"k": n[0] if single and len(ns) == 1 and n else None, "a": addr if ns is not None else "", "n": n, "wide": not single}
            out.append({"owner": own, "dir": r["dir"], "src": me if r["dir"] == "out" else peer, "dst": peer if r["dir"] == "out" else me,
                        **{k: r[k] for k in ("proto", "dport", "macro", "comment")}, "file": r["at"][0], "line": r["line"],
                        "common": common, "half": False})
    return out


def half_open(fl, firewalls, machines, ips):
    """Flows allowed on one side only: an outgoing rule on A to B that no incoming rule on B lets in, or the reverse.
    Only between two single machines, and only where the other side filters that direction."""
    by_id = {str(m["id"]): m for m in machines if m["id"]}
    fw_of = {key(by_id[c]["name"]) if c in by_id else key(fw["name"]): fw for c, fw in firewalls.items()}
    addrs = {}
    for k, ip in [(key(m["name"]), m["ip"]) for m in machines] + [(key(h), ip) for h, ip in ips.items()]:
        if ip_or_none(ip):
            addrs.setdefault(k, set()).add(ip_or_none(ip))
    for f in fl:
        a, b = f["src"]["k"], f["dst"]["k"]
        if not a or not b or a == b:
            continue
        other, need = (b, "in") if f["dir"] == "out" else (a, "out")
        fw = fw_of.get(other)
        if not fw or fw["enabled"] is False:
            continue
        rules = [r for r in fw["rules"] + fw["common"] if r["dir"] == need]
        # Proxmox defaults: input DROP, output ACCEPT. A module's own default is not read: its outgoing rules hint at DROP.
        policy = fw["input_policy"] if need == "in" else fw["output_policy"] or ("DROP" if rules else "ACCEPT")
        if policy == "ACCEPT":
            continue
        mine = addrs.get(f["owner"])
        if mine and not any(same_traffic(r, f) and (nets(r["source" if need == "in" else "dest"]) is None or
                                           any(ip in n for ip in mine for n in nets(r["source" if need == "in" else "dest"])))
                   for r in rules):
            f["half"] = True
            yield f


def drift(cfg, machines, firewalls, groups, ips, playbooks, inv_text, fl=(), cap=None, descs=None, listed=None):
    """Inconsistencies between Tofu, the firewalls, the inventory and the playbooks. Each finding:
    {kind, severity (warn|info), machine (page key), file, line, msg (English template), vars}."""
    inv_lines = inv_text.splitlines()
    inv_line = lambda h: next((i + 1 for i, l in enumerate(inv_lines) if re.match(rf"\s+{re.escape(h)}:(\s|$)", l)), 1)
    hosts = {key(h): h for h in ips}
    tofu = {key(m["name"]): m for m in machines}
    by_id = {str(m["id"]): m for m in machines if m["id"]}
    outside = {key(h) for g in (cfg["node_group"], *bare_groups(cfg)) for h in groups.get(g, [])}
    got = {}
    for plays in playbooks.values():
        for p in plays:
            for h in p["hosts"]:
                got.setdefault(key(h), set()).update(p["roles"])
    out = []

    def add(kind, sev, machine, file, line, msg, ident="", **v):
        # id: what the finding is about, not its numbers, so accepting it survives a value change.
        fid = f"{kind}:{machine}" + (f":{ident}" if ident else "")
        out.append({"id": fid, "kind": kind, "severity": sev, "machine": machine, "file": file, "line": line, "msg": msg, "vars": v})

    for k, m in sorted(tofu.items()):
        a, b = ip_or_none(m["ip"]), ip_or_none(ips.get(hosts.get(k)))
        if k not in hosts:
            add("not_in_inventory", "warn", k, m["file"], m["line"], "{name} is created by Tofu but is not in the inventory", name=m["name"])
        elif a and b and a != b:
            add("ip_mismatch", "warn", k, m["file"], m["line"], "{name}: Tofu gives {tofu}, the inventory {inventory}",
                name=m["name"], tofu=str(a), inventory=str(b))
    for k, h in sorted(hosts.items()):
        if k not in tofu and k not in outside:
            add("not_in_tofu", "info", k, cfg["inventory"], inv_line(h), "{name} is in the inventory but no Tofu block creates it", name=h)
        if k not in got:
            add("no_playbook", "info", k, cfg["inventory"], inv_line(h), "{name} is in the inventory but no playbook targets it", name=h)
        t = tofu.get(k, {}).get("description")
        if cfg.get("require_description") and not (t or (descs or {}).get(h)):
            add("no_description", "warn", k, cfg["inventory"], inv_line(h),
                "{name} has no description: say what it is for (Tofu description, or a description host variable)", name=h)
        elif t and descs and descs.get(h) and descs[h] != t:
            add("description_mismatch", "warn", k, cfg["inventory"], inv_line(h),
                "{name}: the inventory description differs from Tofu's; keep one", name=h)
        if listed is not None and h.lower() not in listed and k not in listed:
            add("not_in_host_table", "warn", k, cfg["inventory"], inv_line(h), "{name} is missing from the host table of {table}",
                name=h, table=cfg["host_table"])
        missing = [r for r in cfg.get("required_roles") or [] if r not in got.get(k, ())]
        if missing:
            add("required_roles", "warn", k, cfg["inventory"], inv_line(h), "{name} does not get the required roles: {roles}",
                name=h, roles=", ".join(missing))
    for cid, fw in firewalls.items():
        m = by_id.get(cid)
        k, name = (key(m["name"]), m["name"]) if m else (key(fw["name"]), fw["name"])
        if not m and k not in hosts:
            add("firewall_orphan", "warn", k, fw["file"], fw["line"], "Firewall {name} targets id {id}, which matches no machine", name=name, id=cid)
        elif fw["enabled"] is False and fw["rules"]:
            add("firewall_off", "warn", k, *fw["options"], "{name}: the guest firewall is turned off, its rules protect nothing", name=name)
        elif fw["options"] is None and fw["rules"]:
            add("firewall_no_options", "info", k, fw["file"], fw["line"],
                "{name}: rules without firewall options; Proxmox keeps a guest firewall off until it is turned on", name=name)
    for f in half_open(fl, firewalls, machines, ips):
        what = (f["proto"] or f["macro"] or "all") + (f"/{f['dport']}" if f["dport"] else "")
        if f["dir"] == "out":
            add("half_open", "info", f["owner"], f["file"], f["line"], "{src} may send {what} to {dst}, but no rule on {dst} lets it in",
                ident=f"{f['src']['k']}>{f['dst']['k']}:{what}", src=f["src"]["k"], dst=f["dst"]["k"], what=what)
        else:
            add("half_open", "info", f["owner"], f["file"], f["line"], "{dst} lets {what} in from {src}, but no rule on {src} lets it out",
                ident=f"{f['src']['k']}>{f['dst']['k']}:{what}", src=f["src"]["k"], dst=f["dst"]["k"], what=what)
    for n, c in (cap or {}).items():
        for f, what, scale in CAP:
            if f == "memory" and c.get("memory_used") is not None:
                # Known use (guest_nodes_file) replaces the sum of ceilings: a container's memory is a limit, not a reservation.
                # ponytail: fixed 90 % threshold, make it a setting if someone needs another
                if c["total"].get(f) is not None and c["memory_used"] > 0.9 * c["total"][f]:
                    add("memory_pressure", "warn", n, "", 0, "{node}'s guests use {used} GiB of memory, over 90% of the {total} declared",
                        node=c["name"], used=f"{round(c['memory_used'] / scale, 1):g}", total=f"{round(c['total'][f] / scale, 2):g}")
                continue
            if c["total"].get(f) is not None and c[f] > c["total"][f]:
                if f == "disk" and c[f] >= 1024:  # as the page shows it: TB of 1024 GB
                    scale, what = 1024, "TB of disk"
                add("over_allocated", "warn", n, "", 0, "{node} gives its guests {used} {what}, more than the {total} declared", ident=f,
                    node=c["name"], used=f"{round(c[f] / scale, 2):g}", total=f"{round(c['total'][f] / scale, 2):g}", what=what)
    accepted = cfg.get("accepted_findings") or {}
    for f in out:
        if f["id"] in accepted:
            f["accepted"] = accepted[f["id"]]
    return sorted(out, key=lambda f: (f["severity"] != "warn", f["kind"], "accepted" in f, f["file"], f["line"]))


# (field, unit in messages, declared unit / Tofu unit): Tofu gives memory in MiB, node_capacity declares it in GiB.
CAP = (("cores", "vCPU", 1), ("memory", "GiB of memory", 1024), ("disk", "GB of disk", 1))


def num(v):
    """A literal whole number as Tofu writes it ("2048", "2048 # note"), else None (a variable, nothing)."""
    m = re.fullmatch(r"(\d+)\s*(#.*)?", str(v if v is not None else "").strip())
    return int(m.group(1)) if m else None


REPO_KEYS = ("accepted_findings", "vcpu_ratio", "node_capacity", "required_roles", "host_table", "require_description", "bare_metal_group",
             "schedules_file", "timezones", "display_timezone")
FINDING_ID = re.compile(r"[a-z_]+:[^\s]{1,200}")


def repo_settings(cfg, repo):
    """(values of REPO_KEYS read from the repository's settings file, its repo-relative path or None, error or "")."""
    rel = str(cfg.get("repo_settings") or "")
    if not rel or rel.startswith(("/", "\\")) or ".." in pathlib.PurePosixPath(rel).parts:
        return {}, None, ""
    path = repo / rel
    if not path.is_file():
        return {}, rel, ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        return {}, rel, f"{rel}: {e}"
    # Values of the wrong type are left out (the settings' value stays), not guessed.
    ok = {"accepted_findings": lambda v: isinstance(v, dict) and all(isinstance(i, str) and isinstance(r, str) for i, r in v.items()),
          "vcpu_ratio": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
          "node_capacity": lambda v: isinstance(v, dict) and all(isinstance(c, dict) for c in v.values()),
          "required_roles": lambda v: isinstance(v, list) and all(isinstance(r, str) for r in v),
          "host_table": lambda v: isinstance(v, str), "require_description": lambda v: isinstance(v, bool),
          "bare_metal_group": lambda v: isinstance(v, str) or isinstance(v, list) and all(isinstance(g, str) for g in v),
          "schedules_file": lambda v: isinstance(v, str), "display_timezone": lambda v: isinstance(v, str),
          "timezones": lambda v: isinstance(v, dict) and all(isinstance(z, str) for z in v.values())}
    bad = [k for k in REPO_KEYS if k in raw and not ok[k](raw[k])]
    return {k: raw[k] for k in REPO_KEYS if k in raw and k not in bad}, rel, f"{rel}: wrong type for {', '.join(bad)}" if bad else ""


# ---------- Renovate: which updates merge themselves (renovate_file in the repo), and the open pull requests ----------
AUTOMERGE = "Cairn IaC: automerge"           # description of the rule the page edits
NO_AUTOMERGE = "Cairn IaC: no automerge: "  # prefix of the exclusions it adds (the reason follows)
UPDATE_TYPES = ("major", "minor", "patch", "pin", "digest", "pinDigest")
DEP_NAME = re.compile(r"[A-Za-z0-9@][A-Za-z0-9@._/:-]{0,199}")


def repo_rel(v):
    """A repo-relative path from a setting, or "" when empty or leaving the repository."""
    rel = str(v or "")
    return "" if not rel or rel.startswith(("/", "\\")) or ".." in pathlib.PurePosixPath(rel).parts else rel


def json_object(repo, rel):
    """(text, parsed object) of a JSON file in the repository; ("", {}) when absent; Refused when not an object."""
    path = repo / rel
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    try:
        data = json.loads(old) if old.strip() else {}
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        raise Refused("{file} is not a JSON object: edit it in the file", file=rel)
    return old, data


def renovate_policy(cfg, repo):
    """What the Renovate config says merges itself: the managed rule's update types, the rules that turn automerge off.
    None when the setting is empty; {missing: True} when the file is not in the repository."""
    rel = repo_rel(cfg.get("renovate_file"))
    if not rel:
        return None
    out = {"file": rel, "missing": not (repo / rel).is_file(), "types": [], "rule": None, "excluded": [], "global": False, "error": ""}
    try:
        _, raw = json_object(repo, rel)
    except Refused:
        out["error"] = f"{rel}: not a JSON object"
        return out
    rules = [r for r in raw.get("packageRules") or [] if isinstance(r, dict)] if isinstance(raw.get("packageRules"), list) else []
    match = lambda r: {k: v for k, v in r.items() if k.startswith(("match", "exclude"))}
    at = next((i for i, r in enumerate(rules) if r.get("description") == AUTOMERGE), None)
    if at is not None:
        r = rules[at]
        out["rule"] = {"match": {k: v for k, v in match(r).items() if k != "matchUpdateTypes"}, "on": r.get("automerge") is True,
                       "platform": r.get("platformAutomerge") is True}
        out["types"] = [x for x in r.get("matchUpdateTypes") or [] if x in UPDATE_TYPES] if r.get("automerge") is True else []
    out["global"] = raw.get("automerge") is True
    for i, r in enumerate(rules):
        if r.get("automerge") is False and i != at:
            d = str(r.get("description") or "")
            # Renovate applies rules in order: an exclusion placed before the automerge rule is overridden by it.
            out["excluded"].append({"description": d[len(NO_AUTOMERGE):] if d.startswith(NO_AUTOMERGE) else d, "match": match(r),
                                    "managed": d.startswith(NO_AUTOMERGE), "shadowed": at is not None and i < at})
    return out


def automerge_edit(op, cfg, repo):
    """The edits of the Updates view on the Renovate config: automerge types, add or remove an exclusion."""
    rel = repo_rel(cfg.get("renovate_file"))
    if not rel or not rel.endswith(".json"):
        raise Refused("No Renovate config in the repository (Settings: renovate_file)")
    old, raw = json_object(repo, rel)
    if not old:
        raise Refused("{file} is not in the repository", file=rel)
    rules = raw.setdefault("packageRules", [])
    if not isinstance(rules, list):
        raise Refused("{file} is not a JSON object: edit it in the file", file=rel)
    if op["op"] == "automerge":
        types = op.get("types")
        if not isinstance(types, list) or not all(x in UPDATE_TYPES for x in types):
            raise Refused("Invalid {what}: {value}", what="update types", value=json.dumps(types)[:60])
        types = [x for x in UPDATE_TYPES if x in types]
        r = next((r for r in rules if isinstance(r, dict) and r.get("description") == AUTOMERGE), None)
        if r is None:
            if not types:
                raise Refused("Nothing changes")
            # first, so that the exclusions after it win (Renovate: the last matching rule wins)
            rules.insert(0, r := {"description": AUTOMERGE})
        if types:
            r.update(matchUpdateTypes=types, automerge=True, platformAutomerge=True)
            msg = f"renovate: automerge {', '.join(types)}"
        else:
            r["automerge"] = False  # off, its conditions kept for next time
            msg = "renovate: automerge off"
    else:
        dep, reason = str(op.get("dep") or "").strip(), op.get("reason")
        if not DEP_NAME.fullmatch(dep):
            raise Refused("Invalid {what}: {value}", what="dependency", value=dep[:60])
        mine = lambda r: isinstance(r, dict) and str(r.get("description") or "").startswith(NO_AUTOMERGE) and r.get("matchDepNames") == [dep]
        if reason is None:
            if not any(mine(r) for r in rules):
                raise Refused("Nothing changes")
            rules[:] = [r for r in rules if not mine(r)]
            msg = f"renovate: automerge {dep} again"
        else:
            reason = str(reason).strip()
            if not reason or len(reason) > 200 or "\n" in reason:
                raise Refused("A reason is required (200 characters at most) to keep a dependency out of automerge")
            rules[:] = [r for r in rules if not mine(r)] + [{"description": NO_AUTOMERGE + reason, "matchDepNames": [dep], "automerge": False}]
            msg = f"renovate: no automerge for {dep} ({reason})"
    return {"files": [(rel, old, json.dumps(raw, ensure_ascii=False, indent=2) + "\n")], "message": msg, "targets": []}


def pr_updates(body):
    """The updates of a Renovate pull request, from the table at the top of its description: [{dep, type, change}]."""
    cols, rows = None, []
    for line in (body or "").splitlines():
        line = line.strip()
        if not line.startswith("|"):
            if cols:
                break
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if cols is None:
            cols = cells if "Package" in cells and "Update" in cells else None
            continue
        if not line.strip("|-: "):
            continue
        d = dict(zip(cols, cells))
        m = re.match(r"\[([^\]]+)\]", d.get("Package", ""))
        rows.append({"dep": (m.group(1) if m else d.get("Package", "")).strip(), "type": d.get("Update", ""),
                     "change": " ".join(d.get("Change", "").replace("`", "").split())})
    return rows


def renovate_prs(get, repo):
    """Open Renovate pull requests of a Forgejo/Gitea repository, with their CI state; get(path) returns parsed JSON."""
    out = []
    for p in get(f"/repos/{repo}/pulls?state=open&limit=50"):
        body, ref = p.get("body") or "", (p.get("head") or {}).get("ref") or ""
        if not ref.startswith("renovate/") and "Renovate" not in body:
            continue
        m = re.search(r"\*\*Automerge\*\*: (\w+)", body)
        sha = (p.get("head") or {}).get("sha") or ""
        st = get(f"/repos/{repo}/commits/{sha}/status") if sha else {}
        out.append({"number": p.get("number"), "title": p.get("title") or "", "url": p.get("html_url") or "", "created": p.get("created_at") or "",
                    "labels": [l.get("name") for l in p.get("labels") or []], "updates": pr_updates(body),
                    "automerge": None if not m else m.group(1) == "Enabled", "mergeable": p.get("mergeable"),
                    "ci": (st.get("state") or "none") if st.get("total_count") else "none"})
    return sorted(out, key=lambda x: x["number"] or 0)


# ---------- schedules: what runs by itself and when (timers and cron jobs of the roles and playbooks, plus a file) ----------
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SHORTHAND = {"minutely": "*:*:00", "hourly": "*:00", "daily": "00:00", "weekly": "Mon 00:00", "monthly": "*-*-01 00:00"}
# Debian's /etc/crontab runs the /etc/cron.<period>/ folders at these times (with anacron installed, later in the morning).
CRON_DIRS = {"hourly": "17 * * * *", "daily": "25 6 * * *", "weekly": "47 6 * * 7", "monthly": "52 6 1 * *"}
CRON_SPECIAL = {"hourly": "0 * * * *", "daily": "0 0 * * *", "weekly": "0 0 * * 0", "monthly": "0 0 1 * *", "yearly": "0 0 1 1 *", "annually": "0 0 1 1 *"}
# First match on the job's name, then on its description; a file's `category:` wins.
CATEGORIES = (("updates", r"updat|upgrade|release|renovate|series|\bapt"),
              ("backups", r"backup|snapshot|vzdump|dump|export|pull|repl|bookmark|verify"),
              ("certificates", r"cert"),
              ("reports", r"report|bilan|check|expir|remind|rappel|metric|health|fresh|cerberus|complian"),
              ("maintenance", r"reboot|prune|purge|scrub|trim|clean|\bgc\b|rotat|tmpfiles|man-db|logrotate"))
DEFAULT_RUN = 10  # minutes a run is taken to last when nothing says otherwise (`duration:` in the file)
TIMER_LINE = re.compile(r"^\s*(OnCalendar|OnUnitActiveSec)\s*=\s*(.+?)\s*$")
TIMER_NAME = re.compile(r"((?:\{\{.*?\}\}|[\w@.-])+)\.timer\b")
DEST_NAME = re.compile(r"dest:\s*[\"']?\S*/((?:\{\{.*?\}\}|[^/\s\"'])+)[\"']?\s*$")
CRON_DIR = re.compile(r"dest:\s*[\"']?/etc/cron\.(hourly|daily|weekly|monthly)/([\w.-]+)")
JINJA = re.compile(r"\{\{\s*(.*?)\s*\}\}")


def numbers(field, lo, hi):
    """Sorted values of a cron or OnCalendar field ("*", "1,3", "1-5", "01..07", "*/15"); None when not understood."""
    out = set()
    for part in str(field).split(","):
        rng, _, step = part.partition("/")
        if step and (not step.isdigit() or int(step) == 0):
            return None
        if rng == "*":
            a, b = lo, hi
        else:
            m = re.fullmatch(r"(\d+)(?:(?:-|\.\.)(\d+))?", rng)
            if not m:
                return None
            a = int(m.group(1))
            b = int(m.group(2)) if m.group(2) else hi if step else a
        if not lo <= a <= b <= hi:
            return None
        out.update(range(a, b + 1, int(step) if step else 1))
    return sorted(out)


def parse_calendar(spec):
    """A systemd OnCalendar value (the forms timers use) or a time span (OnUnitActiveSec): {"every": minutes} or
    {"days": [0=Mon..6] or None, "dom": [day of month] or None, "months": None, "times": [[h, m]], "tz": zone or None};
    None when not understood. ponytail: no years, seconds dropped."""
    s = " ".join(str(spec).split())
    m = re.fullmatch(r"(\d+)\s*(s|sec|m|min|h|hr|hour|d|day)s?", s)
    if m:
        return {"every": int(m.group(1)) * {"s": 1 / 60, "sec": 1 / 60, "m": 1, "min": 1, "h": 60, "hr": 60, "hour": 60, "d": 1440, "day": 1440}[m.group(2)]}
    parts = s.split()
    tz = None
    if parts and (parts[-1] in ("UTC", "GMT") or "/" in parts[-1] and not re.search(r"[\d*]", parts[-1])):
        tz = parts.pop()
    if len(parts) == 1 and parts[0].lower() in SHORTHAND:
        parts = SHORTHAND[parts[0].lower()].split()
    days = None
    if parts and re.fullmatch(r"[A-Za-z][A-Za-z.,]*", parts[0]):
        days = set()
        for chunk in parts.pop(0).lower().split(","):
            a, _, b = chunk.partition("..")
            if a[:3] not in DAYS or (b or a)[:3] not in DAYS:
                return None
            ia, ib = DAYS.index(a[:3]), DAYS.index((b or a)[:3])
            days |= set(range(ia, ib + 1)) if ia <= ib else set(range(ia, 7)) | set(range(0, ib + 1))
    dom = months = None
    if parts and "-" in parts[0] and ":" not in parts[0]:
        date = parts.pop(0).split("-")
        # ponytail: a year is not kept (a one-off date counts every year)
        mo, d = (date[-2] if len(date) >= 2 else "*"), date[-1]
        dom = None if d == "*" else numbers(d, 1, 31)
        months = None if mo == "*" else numbers(mo, 1, 12)
        if d != "*" and not dom or mo != "*" and not months:
            return None
    if len(parts) != 1 or len(parts[0].split(":")) not in (2, 3):
        return None
    h, mi = parts[0].split(":")[:2]
    if h == "*":
        if mi == "*":
            return {"every": 1}
        m = re.fullmatch(r"\d+/([1-9]\d*)", mi)
        # ponytail: "*:MM" counts as every hour, the minute is dropped
        return {"every": int(m.group(1))} if m else {"every": 60} if mi.isdigit() else None
    hours, mins = numbers(h, 0, 23), numbers(mi, 0, 59)
    if not hours or not mins:
        return None
    return {"days": sorted(days) if days else None, "dom": dom, "months": months, "times": [[a, b] for a in hours for b in mins], "tz": tz}


def parse_cron(spec):
    """A five-field cron line (or @daily…) the same way as parse_calendar; None when not understood (@reboot)."""
    s = str(spec).strip()
    s = CRON_SPECIAL.get(s.lstrip("@"), s)
    f = s.split()
    if len(f) != 5:
        return None
    mi, h, day, month, wd = f
    if h == "*":
        m = re.fullmatch(r"(?:\*|\d+-\d+)/([1-9]\d*)", mi)
        mins = numbers(mi, 0, 59)
        return {"every": int(m.group(1))} if m else {"every": 60 / len(mins)} if mins else None
    hours, mins = numbers(h, 0, 23), numbers(mi, 0, 59)
    dom = None if day == "*" else numbers(day, 1, 31)
    months = None if month == "*" else numbers(month, 1, 12)
    days = None if wd == "*" else numbers(wd, 0, 7)
    if not hours or not mins or any(f != "*" and not v for f, v in ((day, dom), (month, months), (wd, days))):
        return None
    if dom and days:  # cron runs when the day of month OR the weekday matches: not one calendar here, say so
        return None
    return {"days": sorted({(d + 6) % 7 for d in days}) if days else None, "dom": dom, "months": months,
            "times": [[a, b] for a in hours for b in mins], "tz": None}


def render_vars(s, scope, depth=4):
    """`{{ var }}`, `{{ item.0 }}`, `{{ item.name | lower }}` filled from scope; None when one stays unresolved.
    ponytail: a path and the filters lower, upper, string, trim, default(literal); no other Jinja."""
    def one(m):
        expr, *filters = [p.strip() for p in m.group(1).split("|")]
        v = scope
        try:
            for k in expr.split("."):
                v = v[int(k)] if isinstance(v, list) and k.isdigit() else v[k]
        except (KeyError, IndexError, TypeError):
            d = next((re.fullmatch(r"default\(\s*['\"]?(.*?)['\"]?\s*\)", f) for f in filters if f.startswith("default")), None)
            if not d:
                raise KeyError(expr)
            v = d.group(1)
        for f in filters:
            v = str(v).lower() if f == "lower" else str(v).upper() if f == "upper" else str(v).strip() if f in ("string", "trim") else v
            if not f.startswith("default") and f not in ("lower", "upper", "string", "trim"):
                raise KeyError(f)
        if isinstance(v, (dict, list)):
            raise KeyError(expr)
        return str(v)
    s = str(s)
    for _ in range(depth):
        if "{{" not in s:
            return s
        try:
            s = JINJA.sub(one, s)
        except KeyError:
            return None
    return None if "{{" in s else s


def yaml_vars(*paths):
    """Variables of these YAML files, later ones winning; unreadable or missing files skipped."""
    out = {}
    for p in paths:
        try:
            v = yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else None
        except (OSError, yaml.YAMLError):
            v = None
        out.update(v if isinstance(v, dict) else {})
    return out


def task_list(node):
    """Every task dict of a task list, blocks opened."""
    for t in node if isinstance(node, list) else []:
        if isinstance(t, dict):
            yield t
            for k in ("block", "rescue", "always"):
                yield from task_list(t.get(k))


def role_calls(tasks):
    """(role, tasks_from or "") of each include_role / import_role in a task list, blocks opened."""
    out = []
    for t in task_list(tasks):
        for k in ("include_role", "import_role", "ansible.builtin.include_role", "ansible.builtin.import_role"):
            a = t.get(k)
            if isinstance(a, dict) and isinstance(a.get("name"), str):
                out.append((a["name"], str(a.get("tasks_from") or "").removesuffix(".yml")))
    return out


def task_files(tasks):
    """The task files an include_tasks / import_tasks of this list names, without ".yml", blocks opened."""
    out = []
    for t in task_list(tasks):
        for k in ("include_tasks", "import_tasks", "ansible.builtin.include_tasks", "ansible.builtin.import_tasks"):
            a = t.get(k)
            a = a.get("file") if isinstance(a, dict) else a
            if isinstance(a, str):
                out.append(a.split()[0].removesuffix(".yml") if a.strip() else "")
    return [f for f in out if f]


def when_holds(expr, scope):
    """A simple `when:` (var, not var, with | bool, | default(x), | length > 0) against these variables; None when not
    understood (the host is kept)."""
    m = re.fullmatch(r"(not\s+)?(\w+)((?:\s*\|\s*(?:bool|default\([^)]*\)))*)(\s*\|\s*length\s*>\s*0)?", str(expr).strip())
    if not m:
        return None
    v = scope.get(m.group(2))
    if v is None:
        d = re.search(r"default\(\s*['\"]?(.*?)['\"]?\s*\)", m.group(3) or "")
        if not d:
            return None
        v = "" if d.group(1) in ("[]", "{}") else d.group(1)
    if m.group(4):
        b = len(v) > 0 if isinstance(v, (list, dict, str)) else bool(v)
    else:
        b = v if isinstance(v, bool) else str(v).strip().lower() in ("true", "yes", "1", "on")
    return b != bool(m.group(1))


def timers_in(text, scope):
    """(name, spec, description, line) of each OnCalendar / OnUnitActiveSec in a file; a task's `loop:` gives one each
    (items whose value does not resolve, such as the service half of a unit loop, are left out)."""
    lines = text.splitlines()
    out = []
    for i, l in enumerate(lines):
        m = TIMER_LINE.match(l)
        if not m or l.lstrip().startswith("#"):
            continue
        name, desc = None, ""
        for j in range(i - 1, max(-1, i - 40), -1):
            if TIMER_LINE.match(lines[j]):
                break
            d = re.search(r"Description=(.+)", lines[j])
            if d and not desc:
                desc = d.group(1).strip()
            n = TIMER_NAME.search(lines[j]) or DEST_NAME.search(lines[j])
            if n:
                name = re.sub(r"\.\{\{[^}]*\}\}$", "", n.group(1))  # unit.{{ item.key }}: the suffix comes from the loop
                break
        loop, when = None, ""
        for j in range(i + 1, min(len(lines), i + 80)):  # the task's own `when:` (role tasks at column 0, play tasks at 4)
            if re.match(r"^(?:    )?- name:", lines[j]):
                break
            w = re.match(r"^(?:  |      )when:\s*(.+?)\s*$", lines[j])
            if w:
                when = w.group(1)
                break
        if "item" in m.group(2) + (name or ""):
            for j in range(i + 1, min(len(lines), i + 60)):
                lm = re.match(r"^(\s*)loop:\s*(.*)$", lines[j])
                if lm:
                    body = lm.group(2)
                    if not body:  # block list: the lines indented under loop:
                        block = []
                        for x in lines[j + 1:]:
                            if x.strip() and len(x) - len(x.lstrip()) <= len(lm.group(1)):
                                break
                            block.append(x)
                        body = "\n".join(block)
                    try:
                        loop = yaml.safe_load(body)
                    except yaml.YAMLError:
                        loop = None
                    v = re.fullmatch(r"\{\{\s*(\w+)\s*\}\}", loop) if isinstance(loop, str) else None
                    loop = scope.get(v.group(1)) if v else loop
                    break
                if re.match(r"^\s*- name:", lines[j]) and j > i + 1:
                    break
        for sc in ([{**scope, "item": it} for it in loop] if isinstance(loop, list) else [scope]):
            spec = render_vars(m.group(2), sc)
            if spec is None and isinstance(loop, list):
                continue
            n = render_vars(name, sc) if name else None
            if n and n.endswith(".service"):
                continue
            out.append((re.sub(r"\.timer$", "", n or name or "?"), spec or m.group(2), render_vars(desc, sc) or desc, i + 1, m.group(1), when))
    return out


def crons_in(text, scope):
    """(name, cron spec, description, line) of each ansible cron task in a task file or playbook, and of each file
    copied into /etc/cron.<period>/; state absent left out."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return []
    tasks = []
    for p in doc if isinstance(doc, list) else []:
        if isinstance(p, dict) and "hosts" in p:
            tasks += [*task_list(p.get("pre_tasks")), *task_list(p.get("tasks")), *task_list(p.get("post_tasks"))]
        elif isinstance(p, dict):
            tasks += list(task_list([p]))
    lines, out = text.splitlines(), []
    for t in tasks:
        a = t.get("ansible.builtin.cron", t.get("cron"))
        if not isinstance(a, dict) or render_vars(a.get("state", "present"), scope) == "absent":
            continue
        spec = a.get("special_time") or " ".join(str(a.get(k, "*")) for k in ("minute", "hour", "day", "month", "weekday"))
        name = str(a.get("name") or t.get("name") or "cron")
        at = next((i + 1 for i, l in enumerate(lines) if name in l), 1)
        out.append((name, render_vars(spec, scope) or spec, render_vars(t.get("name", ""), scope) or "", at))
    for i, l in enumerate(lines):
        m = CRON_DIR.search(l)
        if m:
            out.append((m.group(2), CRON_DIRS[m.group(1)], f"/etc/cron.{m.group(1)}/{m.group(2)}", i + 1))
    return out


def category(name, desc, given=None):
    if given in [c for c, _ in CATEGORIES] + ["other"]:  # a known word only: it becomes a CSS class in the page
        return given
    for text in (name, desc):
        for c, pat in CATEGORIES:
            if re.search(pat, str(text), re.I):
                return c
    return "other"


def zone(name):
    """A tz database zone, UTC when unknown (or when the system has no tz database)."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # ImportError on Python < 3.9, ZoneInfoNotFoundError, ValueError
        import datetime as dt
        return dt.timezone.utc


def host_zone(cfg, host, groups):
    """The zone a host's clock runs in: `timezones` by host, then by group (in the setting's order), then default."""
    tzs = cfg.get("timezones") or {}
    if host in tzs:
        return tzs[host]
    for g, z in tzs.items():
        if g != "default" and host in groups.get(g, ()):
            return z
    return tzs.get("default", "UTC")


def occurrences(p, tz, display, start, days=7):
    """Starts of a calendar schedule over [start, start + days), as "YYYY-MM-DDTHH:MM" in the display zone."""
    import datetime as dt
    src, end, out = zone(tz), start + dt.timedelta(days=days), []
    d0 = start.astimezone(src).date() - dt.timedelta(days=1)
    for i in range(days + 2):
        d = d0 + dt.timedelta(days=i)
        if p["days"] is not None and d.weekday() not in p["days"] or p["dom"] is not None and d.day not in p["dom"] \
                or p.get("months") and d.month not in p["months"]:
            continue
        for h, mi in p["times"]:
            at = dt.datetime(d.year, d.month, d.day, h, mi, tzinfo=src)
            if start <= at < end:
                out.append(at.astimezone(display).strftime("%Y-%m-%dT%H:%M"))
    return sorted(out)


def overlaps(records):
    """Runs that start while another one runs on the same host or the same target, over the week shown: one entry per
    pair, with the first time and how many times. Only a job with a known `duration` counts as running: two short jobs
    started the same minute are no news. System layer left out."""
    import datetime as dt
    ev = []
    for r in records:
        if r["layer"] == "system":
            continue
        on = {key(r["host"])} | ({key(r["target"])} if r["target"] else set())
        for at in r["occurrences"]:
            t0 = dt.datetime.fromisoformat(at)
            ev.append((t0, t0 + dt.timedelta(minutes=r["duration"] or DEFAULT_RUN), on, r))
    ev.sort(key=lambda e: e[0])
    out = {}
    for i, (a0, a1, ka, ra) in enumerate(ev):
        for b0, _, kb, rb in ev[i + 1:]:
            if b0 >= a1:
                break
            common = ka & kb
            if common and ra["name"] != rb["name"] and (ra["duration"] or b0 == a0 and rb["duration"]):
                o = out.setdefault(tuple(sorted((ra["id"], rb["id"]))), {"a": ra["id"], "b": rb["id"], "on": sorted(common), "first": a0.strftime("%Y-%m-%dT%H:%M"), "times": 0})
                o["times"] += 1
    return sorted(out.values(), key=lambda o: o["first"])


def read_schedules(cfg, repo, groups, ips, playbooks, now=None):
    """Every schedule found, one record per (schedule, host), with its starts over the next 7 days in display_timezone;
    plus the overlaps and the external file's state. Never fails on a file it cannot read: that schedule is skipped."""
    import datetime as dt
    display = zone(cfg.get("display_timezone") or "UTC")
    start = (now or dt.datetime.now(display)).astimezone(display).replace(hour=0, minute=0, second=0, microsecond=0)
    allhosts = sorted(ips)
    inv_dir = (repo / cfg["inventory"]).parent
    gvars = yaml_vars(*sorted(p for p in (inv_dir / "group_vars/all").glob("*.yml") if ".sops." not in p.name), inv_dir / "group_vars/all.yml")
    host_groups = {h: [g for g, hs in groups.items() if h in hs] for h in allhosts}
    hvars = {h: yaml_vars(*[inv_dir / f"group_vars/{g}.yml" for g in host_groups[h]], inv_dir / f"host_vars/{h}.yml") for h in allhosts}
    roles_dir = repo / cfg["roles"]
    role_dirs = sorted(p for p in roles_dir.iterdir() if p.is_dir()) if roles_dir.exists() else []
    # Who runs which part of a role: (host, "") for the whole role, (host, "x") for include_role tasks_from: x only.
    # parts: what each task file of a role runs in turn, its own include_tasks / import_tasks and other roles.
    calls, parts = {}, {}
    for d in role_dirs:
        try:
            meta = yaml.safe_load((d / "meta/main.yml").read_text(encoding="utf-8")) if (d / "meta/main.yml").is_file() else {}
        except yaml.YAMLError:
            meta = {}
        deps = [(r if isinstance(r, str) else r.get("role") or r.get("name"), "") for r in (meta or {}).get("dependencies") or []]
        for tf in sorted((d / "tasks").glob("*.yml")):
            try:
                tasks = yaml.safe_load(tf.read_text(encoding="utf-8"))
            except yaml.YAMLError:
                continue
            deps += role_calls(tasks)
            parts[d.name, tf.stem] = role_calls(tasks) + [(d.name, x) for x in task_files(tasks)]
        calls[d.name] = deps
    runs = {}
    for f in sorted((repo / cfg["playbooks"]).glob("*.yml")):
        try:
            plays = yaml.safe_load(f.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        for p in plays if isinstance(plays, list) else []:
            if not isinstance(p, dict) or "hosts" not in p:
                continue
            todo = [(r if isinstance(r, str) else r.get("role") or r.get("name"), "") for r in p.get("roles") or []]
            todo += role_calls((p.get("pre_tasks") or []) + (p.get("tasks") or []) + (p.get("post_tasks") or []))
            seen = set()
            while todo:
                r, tf = todo.pop()
                if not isinstance(r, str) or (r, tf) in seen:
                    continue
                seen.add((r, tf))
                runs.setdefault(r, {}).setdefault(tf, set()).update(resolve_hosts(p["hosts"], groups, allhosts))
                # ponytail: a whole role is taken to run all its files, a tasks_from part itself and what it includes (`when:` not read)
                todo += parts.get((r, tf), []) if tf else calls.get(r, [])
    found = []  # (name, spec, how, desc, file, line, hosts, when)
    for d in role_dirs:
        role_vars = yaml_vars(d / "vars/main.yml")  # above host_vars in Ansible, below them here only for when:
        scope = {**yaml_vars(d / "defaults/main.yml"), **gvars, **role_vars, "_role_vars": role_vars}
        mine = runs.get(d.name, {})
        for f in sorted([*(d / "tasks").glob("*.yml"), *(d / "templates").glob("*.timer*")]):
            text = f.read_text(encoding="utf-8", errors="replace")
            rel = f.relative_to(repo).as_posix()
            hosts = sorted(mine.get("", set()) | (mine.get(f.stem, set()) if f.parent.name == "tasks" and f.stem != "main" else set()))
            for name, spec, desc, line, how, when in timers_in(text, scope):
                found.append((f.name.split(".timer")[0] if name == "?" else name, spec, how, desc, rel, line, hosts, when, scope))
            if f.suffix == ".yml":
                found += [(n, s, "cron", de, rel, li, hosts, "", scope) for n, s, de, li in crons_in(text, scope)]
    for f in sorted((repo / cfg["playbooks"]).glob("*.yml")):
        text = f.read_text(encoding="utf-8", errors="replace")
        try:
            plays = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        spans = play_spans(text.splitlines(), plays)
        play_hosts = lambda line: next((resolve_hosts(p.get("hosts"), groups, allhosts) for p, s, e in spans if s < line <= e and isinstance(p, dict)), [])
        rel = f.relative_to(repo).as_posix()
        for name, spec, desc, line, how, when in timers_in(text, gvars):
            found.append((name, spec, how, desc, rel, line, play_hosts(line), when, gvars))
        found += [(n, s, "cron", de, rel, li, play_hosts(li), "", gvars) for n, s, de, li in crons_in(text, gvars)]
    # the file: schedules set outside the roles (a hypervisor job, a CI cron, the distribution's own timers)
    rel = repo_rel(cfg.get("schedules_file"))
    ext, notes, error = [], {}, ""
    if rel and (repo / rel).is_file():
        try:
            raw = yaml.safe_load((repo / rel).read_text(encoding="utf-8")) or {}
            ext, notes = raw.get("schedules") or [], raw.get("annotations") or {}
            if not isinstance(ext, list) or not isinstance(notes, dict):
                raise ValueError("schedules must be a list and annotations a mapping")
        except (yaml.YAMLError, ValueError, AttributeError) as e:
            ext, notes, error = [], {}, str(e)[:300]
    for i, e in enumerate(ext):
        if not isinstance(e, dict) or not e.get("name") or not (e.get("calendar") or e.get("cron")):
            continue
        hs = e.get("hosts") or ["all"]
        hosts = sorted({h for x in (hs if isinstance(hs, list) else [hs]) for h in (resolve_hosts(x, groups, allhosts) or [x])})
        found.append((str(e["name"]), str(e.get("calendar") or e.get("cron")), "file-cron" if e.get("cron") else "file", str(e.get("description") or ""), rel, 0, hosts, "", {}, e))
    records = []
    for name, spec, how, desc, file, line, hosts, when, scope, *x in found:
        note = notes.get(name)
        e = {**(note if isinstance(note, dict) else {}), **(x[0] if x else {})}
        dur = e.get("duration")
        e["duration"] = dur if isinstance(dur, int) and not isinstance(dur, bool) and 0 <= dur <= 10080 else 0  # minutes, a week at most
        p = parse_cron(spec) if how in ("cron", "file-cron") else parse_calendar(spec)
        # a simple `when:` on the task, read per host (host_vars, group_vars): a timer only on Docker build hosts stays there
        hosts = [h for h in hosts if not when or when_holds(when, {**scope, **hvars.get(h, {}), **scope.get("_role_vars", {})}) is not False]
        for h in hosts or ([] if when else ["?"]):
            tz = (p or {}).get("tz") or e.get("timezone") or host_zone(cfg, h, groups)
            occ = occurrences(p, tz, display, start) if p and "times" in p else []
            records.append({
                "id": f"{name}@{h}", "name": name, "host": h, "description": desc, "file": file, "line": line,
                "source": "file" if how.startswith("file") else "repo", "spec": spec, "timer": how in ("OnCalendar", "OnUnitActiveSec") or bool(e.get("timer")),
                "kind": "unknown" if not p else "every" if "every" in p else "calendar", "every": (p or {}).get("every"),
                "days": (p or {}).get("days"), "dom": (p or {}).get("dom"), "tz": tz, "category": category(name, desc, e.get("category")),
                "layer": "system" if e.get("layer") == "system" else "main", "target": e.get("target") or "", "duration": e.get("duration") or 0,
                "note": str(e.get("note") or ""), "when": when, "vzdump": e.get("vzdump") or "", "occurrences": occ, "live": None})
    records.sort(key=lambda r: (r["host"], r["occurrences"][:1], r["name"]))
    return {"timezone": cfg.get("display_timezone") or "UTC", "start": start.strftime("%Y-%m-%d"), "file": rel or None, "error": error,
            "records": records, "overlaps": overlaps(records), "live": None}


def read_live(path, now=None):
    """The collector's file (`live_schedules_file`): {collected, hosts: {host: list-timers JSON or {error}}, backup}; None if unset or unreadable."""
    try:
        raw = json.loads(pathlib.Path(path).read_text(encoding="utf-8")) if path else None
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) and isinstance(raw.get("hosts"), dict) else None


LIVE_MAX_AGE = 3 * 3600


def apply_live(sched, live, display_tz, now=None):
    """Next and last real runs on the records of the hosts read, and the findings: a timer running that nothing
    describes, one described that is not there, a hypervisor backup job missing, unknown or on another schedule."""
    import datetime as dt
    disp = zone(display_tz)
    when = lambda us: dt.datetime.fromtimestamp(us / 1e6, disp).strftime("%Y-%m-%dT%H:%M") if isinstance(us, (int, float)) and us > 0 else ""
    out, recs = [], sched["records"]
    reached = {key(h): v for h, v in live["hosts"].items() if isinstance(v, list)}
    sched["live"] = {"collected": live.get("collected"), "reached": sorted(reached), "unreached": sorted(key(h) for h, v in live["hosts"].items() if not isinstance(v, list))}
    for h, timers in reached.items():
        units = {str(t.get("unit", "")).removesuffix(".timer"): t for t in timers if isinstance(t, dict)}
        mine = [r for r in recs if key(r["host"]) == h and r["timer"]]
        for r in mine:
            t = units.get(r["name"])
            if t:
                r["live"] = {"next": when(t.get("next")), "last": when(t.get("last"))}
            elif r["source"] == "repo" and r["kind"] != "unknown":
                r["live"] = {"missing": True}
                out.append({"id": f"schedule_missing:{h}:{r['name']}", "kind": "schedule_missing", "severity": "info", "machine": h, "file": r["file"], "line": r["line"],
                            "msg": "{unit} is described here for {host}, but {host} has no such timer", "vars": {"unit": r["name"] + ".timer", "host": h.upper()}})
        known = {r["name"] for r in mine}
        orphans = {r["name"]: r for r in recs if r["host"] == "?"}  # described in a role no playbook runs
        for u in sorted(set(units) - known):
            if u in orphans:
                out.append({"id": f"schedule_no_playbook:{h}:{u}", "kind": "schedule_no_playbook", "severity": "info", "machine": h,
                            "file": orphans[u]["file"], "line": orphans[u]["line"],
                            "msg": "{unit} runs on {host} and is described here, but no playbook gives it to {host}", "vars": {"unit": u + ".timer", "host": h.upper()}})
                continue
            out.append({"id": f"schedule_unknown:{h}:{u}", "kind": "schedule_unknown", "severity": "info", "machine": h, "file": sched["file"] or "", "line": 0,
                        "msg": "{unit} runs on {host}, but nothing in the repository describes it", "vars": {"unit": u + ".timer", "host": h.upper()}})
    jobs = live.get("backup")
    if isinstance(jobs, list):
        by_id = {j.get("id"): j for j in jobs if isinstance(j, dict)}
        for r in recs:
            j = by_id.get(r["vzdump"]) if r["vzdump"] else None
            if r["vzdump"] and not j:
                out.append({"id": f"schedule_missing:cluster:{r['vzdump']}", "kind": "schedule_missing", "severity": "warn", "machine": "", "file": r["file"], "line": r["line"],
                            "msg": "The backup job {unit} is described here but the hypervisor has none", "vars": {"unit": r["vzdump"], "host": ""}})
            elif j:
                r["live"] = {"next": when((j.get("next-run") or 0) * 1e6), "last": "", "enabled": bool(j.get("enabled", 1))}
                if str(j.get("schedule", "")).split() != r["spec"].split():
                    out.append({"id": f"schedule_differs:cluster:{r['vzdump']}", "kind": "schedule_differs", "severity": "warn", "machine": "", "file": r["file"], "line": r["line"],
                                "msg": "The backup job {unit} runs at {live}, the file says {spec}", "vars": {"unit": r["vzdump"], "live": j.get("schedule", ""), "spec": r["spec"]}})
        for jid in sorted(set(by_id) - {r["vzdump"] for r in recs}):
            out.append({"id": f"schedule_unknown:cluster:{jid}", "kind": "schedule_unknown", "severity": "warn", "machine": "", "file": sched["file"] or "", "line": 0,
                        "msg": "The backup job {unit} runs on the hypervisor, but nothing in the repository describes it", "vars": {"unit": jid, "host": ""}})
    age = (now or time.time()) - (live.get("collected") or 0)
    if age > LIVE_MAX_AGE:
        out.insert(0, {"id": "live_schedules:stale", "kind": "live_schedules", "severity": "warn", "machine": "", "file": "", "line": 0, "vars": {"hours": int(age // 3600)},
                       "msg": "The real timers were last read {hours} h ago: next and last runs shown may be out of date"})
    return out


def ratio(v):
    """vcpu_ratio as a number between 1 and 64 (a bad value counts as 1)."""
    try:
        return min(max(float(v), 1.0), 64.0)
    except (TypeError, ValueError):
        return 1.0


def capacity(machines, declared, ratio=1):
    """Per node (key): sums of the vCPU, memory and disk Tofu gives its guests; unknown: guests whose value is not
    a literal number; total: the node's capacity from the settings (node_capacity, memory in GiB), in Tofu's units
    (memory in MiB), {} when not declared."""
    out = {}
    blank = lambda n: {"name": n, "guests": 0, **{f: 0 for f, *_ in CAP}, "unknown": {f: [] for f, *_ in CAP}, "total": {}}
    for m in machines:
        if m["node"]:
            c = out.setdefault(key(m["node"]), blank(m["node"]))
            c["guests"] += 1
            for f, *_ in CAP:
                v = num(m[f])
                if v is None:
                    c["unknown"][f].append(m["name"])
                else:
                    c[f] += v
    for n, tot in (declared or {}).items():
        c = out.setdefault(key(n), blank(n))
        c["total"] = {f: num(tot.get(f)) * k for f, _, k in CAP if isinstance(tot, dict) and num(tot.get(f))}
        if "cores" in c["total"]:
            c["cores_declared"] = c["total"]["cores"]
            c["total"]["cores"] = round(c["total"]["cores"] * ratio, 2)
    return dict(sorted(out.items()))


def merge(data):
    """One entry per machine, merged from Tofu, the firewalls and the inventory, as the page shows them."""
    hosts = {key(h): ip for h, ip in data["ips"].items()}
    new = lambda k, name: {"key": k, "name": name, "host": None, "node": None, "id": None, "ip": "", "description": "", "tofu": None, "firewall": None}
    M = {}
    for m in data["tofu"]:
        k = key(m["name"])
        M[k] = {**new(k, m["name"]), "node": m["node"] and key(m["node"]), "id": m["id"], "ip": m["ip"] or hosts.get(k) or "",
                "description": m["description"], "tofu": {f: m[f] for f in ("kind", "address", "cores", "memory", "disk", "file", "line")}}
    by_id = {str(x["id"]): x for x in M.values() if x["id"] is not None}
    for cid, fw in data["firewalls"].items():
        k = key(fw["name"])
        x = by_id.get(cid) or M.get(k) or M.setdefault(k, new(k, fw["name"]))
        x["firewall"] = cid
        x["id"] = x["id"] if x["id"] is not None else int(cid) if cid.isdigit() else None
        x["node"] = x["node"] or (fw["node"] and key(fw["node"]))
    for h, ip in data["ips"].items():
        x = M.setdefault(key(h), new(key(h), h))
        x["ip"], x["host"] = x["ip"] or ip, h
        x["description"] = x["description"] or data.get("descriptions", {}).get(h, "")
    roles, pbs, groups = {}, {}, {}
    for pb, plays in data["playbooks"].items():
        for p in plays:
            for h in p["hosts"]:
                pbs.setdefault(key(h), set()).add(pb)
                roles.setdefault(key(h), set()).update(p["roles"])
    for g, hs in data["groups"].items():
        for h in hs:
            groups.setdefault(key(h), []).append(g)
    phys = {key(h) for h in data["nodes"] + data["bare"]}
    for k, x in M.items():
        x.update(phys=k in phys, groups=groups.get(k, []), roles=sorted(roles.get(k, ())), playbooks=sorted(pbs.get(k, ())))
    return list(M.values())


# What --json prints and the page's "Download JSON" gives: what the page shows, never a file's contents beyond it.
EXPORT = ("title", "rev", "machines", "capacity", "firewalls", "roles", "playbooks", "groups", "findings", "flows", "updates", "schedule")


def collect(cfg, repo):
    over, rs_file, rs_error = repo_settings(cfg, repo)
    cfg = {**cfg, **over}
    machines, firewalls = read_tofu(repo / cfg["tofu_dir"], repo)
    live = guest_nodes(cfg.get("guest_nodes_file"))  # where the guests run now wins over the declared node
    for m in machines:
        m["node"] = live.get(str(m["id"]), m["node"])
    for cid, fw in firewalls.items():
        fw["node"] = live.get(cid, fw["node"])
    groups, direct, ips, playbooks, roles = read_ansible(cfg, repo)
    fl = flows(machines, firewalls, ips)
    cap = capacity(machines, cfg.get("node_capacity"), ratio(cfg.get("vcpu_ratio")))
    for n, used in guest_memory(cfg.get("guest_nodes_file")).items():
        if n in cap:
            cap[n]["memory_used"] = used
    inv_text = (repo / cfg["inventory"]).read_text(encoding="utf-8")
    descs = read_descriptions(inv_text)
    ht = repo_rel(cfg.get("host_table"))
    listed = table_hosts((repo / ht).read_text(encoding="utf-8")) if ht and (repo / ht).is_file() else None
    findings = drift(cfg, machines, firewalls, groups, ips, playbooks, inv_text, fl, cap, descs, listed)
    try:
        sched = read_schedules(cfg, repo, groups, ips, playbooks)
    except Exception as e:  # a value the reader did not expect must not take the whole page down
        sched = {"timezone": cfg.get("display_timezone") or "UTC", "start": "", "file": repo_rel(cfg.get("schedules_file")) or "", "error": f"{type(e).__name__}: {e}"[:300],
                 "records": [], "overlaps": [], "live": None}
    live = read_live(cfg.get("live_schedules_file"))
    if live:
        accepted = cfg.get("accepted_findings") or {}
        for f in apply_live(sched, live, sched["timezone"]):
            findings.append({**f, **({"accepted": accepted[f["id"]]} if f["id"] in accepted else {})})
        findings.sort(key=lambda f: (f["severity"] != "warn", f["kind"], "accepted" in f, f["file"], f["line"]))
    if sched["error"]:
        findings.insert(0, {"id": "schedules_file:" + sched["file"], "kind": "schedules_file", "severity": "warn", "machine": "", "file": sched["file"],
                            "line": 1, "msg": "The schedules file cannot be used: {error}", "vars": {"error": sched["error"]}})
    inv_parent = (repo / cfg["inventory"]).parent.parent
    try:
        pb_prefix = (repo / cfg["playbooks"]).relative_to(inv_parent).as_posix() + "/"
    except ValueError:
        pb_prefix = cfg["playbooks"].rstrip("/") + "/"
    data = {
        "title": cfg["title"], "subtitle": cfg["subtitle"], "lang": cfg["lang"], "rev": git_rev(repo),
        "workflow": cfg["workflow"], "note": cfg["note"], "playbook_prefix": pb_prefix,
        "generic_playbooks": cfg["generic_playbooks"], "links": cfg["links"],
        "paths": {k: pathlib.PurePosixPath(cfg[k]).as_posix() for k in ("inventory", "playbooks", "roles")},
        "nodes": groups.get(cfg["node_group"], []), "bare": bare_hosts(cfg, groups), "bare_groups": bare_groups(cfg),
        "tofu": machines, "firewalls": firewalls, "groups": groups, "direct": direct, "ips": ips, "descriptions": descs,
        "playbooks": playbooks, "roles": roles, "findings": findings, "flows": fl, "capacity": cap, "server": None,
        "repo_settings": {"file": rs_file, "keys": sorted(over), "error": rs_error} if rs_file else None,
        "updates": renovate_policy(cfg, repo), "schedule": sched,
    }
    stale = guest_nodes_stale(cfg.get("guest_nodes_file"))
    if stale is not None:  # what refreshes the file has stopped: say it rather than show old places as current
        findings.insert(0, {"id": "guest_nodes:stale", "kind": "guest_nodes", "severity": "warn", "machine": "", "file": "", "line": 0, "vars": {"hours": stale},
                            "msg": "The file saying where the guests run is missing: the nodes shown are the declared ones" if stale < 0 else
                                   "Where the guests run was last read {hours} h ago: the nodes and memory use shown may be out of date"})
    if rs_error:
        findings.insert(0, {"id": "repo_settings:" + rs_file, "kind": "repo_settings", "severity": "warn", "machine": "", "file": rs_file,
                            "line": 1, "msg": "The repository's settings file cannot be used: {error}", "vars": {"error": rs_error}})
    data["machines"] = merge(data)
    return data


def collect_empty(cfg):
    return {"title": cfg["title"], "subtitle": cfg["subtitle"], "lang": cfg["lang"], "rev": "", "workflow": {}, "note": None,
            "playbook_prefix": "", "generic_playbooks": [], "links": {}, "paths": {"inventory": "", "playbooks": "", "roles": ""},
            "nodes": [], "bare": [], "bare_groups": [], "tofu": [], "firewalls": {}, "groups": {}, "direct": {}, "ips": {}, "descriptions": {}, "playbooks": {}, "roles": {}, "findings": [], "flows": [], "capacity": {}, "machines": [], "server": None, "repo_settings": None, "updates": None, "schedule": None}


def favicon():
    """PNG icon embedded in page.html, also served at /favicon.ico (Safari asks for it and skips SVG icons)."""
    m = re.search(r"data:image/png;base64,([A-Za-z0-9+/=]+)", (HERE / "page.html").read_text(encoding="utf-8"))
    return base64.b64decode(m.group(1))


def render(data):
    page = (HERE / "page.html").read_text(encoding="utf-8")
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\u002f")
    return page.replace("/*DATA*/null", blob).replace("<title>Cairn IaC</title>", f"<title>{escape(data['title'])}</title>")


def guest_nodes(path):
    """{guest id (str): node} from guest_nodes_file; {} when unset, missing or unreadable (the declared nodes stay)."""
    try:
        raw = json.loads(pathlib.Path(path).read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}
    if isinstance(raw, list):
        raw = {g.get("vmid"): g.get("node") for g in raw if isinstance(g, dict)}
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if k is not None and isinstance(v, str) and re.fullmatch(r"[\w.-]{1,64}", v)}


# ponytail: a fixed hour before guest_nodes_file counts as stale; a setting if someone refreshes it less often
GUEST_NODES_MAX_AGE = 3600


def guest_nodes_stale(path, now=None):
    """None: no file asked for, or a fresh one; else hours since it was written (-1: missing)."""
    if not path:
        return None
    try:
        age = (now or time.time()) - os.path.getmtime(path)
    except OSError:
        return -1
    return int(age // 3600) if age > GUEST_NODES_MAX_AGE else None


def guest_memory(path):
    """{node key: MiB its running guests use now} from guest_nodes_file in Proxmox's list form (`mem` in bytes); else {}."""
    try:
        raw = json.loads(pathlib.Path(path).read_text(encoding="utf-8")) if path else []
    except (OSError, ValueError):
        return {}
    out = {}
    for g in raw if isinstance(raw, list) else []:
        if isinstance(g, dict) and g.get("status") == "running" and isinstance(g.get("node"), str) and isinstance(g.get("mem"), (int, float)):
            out[key(g["node"])] = out.get(key(g["node"]), 0) + g["mem"] / 1048576
    return {n: round(v) for n, v in out.items()}


def load_config(path):
    raw = json.loads(path.read_text(encoding="utf-8")) if path else {}
    cfg = {**DEFAULTS, **SERVER, **raw}
    for k in ("git", "firewall_lists"):
        cfg[k] = {**DEFAULTS[k], **(raw.get(k) or {})}
    cfg["base"] = path.parent if path else pathlib.Path.cwd()
    for k in ("guest_nodes_file", "live_schedules_file"):
        if cfg[k]:
            cfg[k] = str(cfg["base"] / cfg[k])
    return cfg


def build(cfg_path, out_path):
    cfg = load_config(cfg_path)
    data = collect(cfg, (cfg["base"] / cfg["repo"]).resolve())
    out_path.write_text(render(data), encoding="utf-8", newline="\n")
    print(f"cairn-iac: {out_path} ({len(data['tofu'])} Tofu machines, {len(data['firewalls'])} firewalls, "
          f"{len(data['ips'])} inventory hosts, {len(data['playbooks'])} playbooks, {len(data['roles'])} roles, "
          f"{len(data['findings'])} drift findings)")


def dump(cfg_path):
    """The collected model as JSON (machines merged, capacity, firewalls, roles, findings, flows)."""
    cfg = load_config(cfg_path)
    data = collect(cfg, (cfg["base"] / cfg["repo"]).resolve())
    print(json.dumps({k: data[k] for k in EXPORT}, ensure_ascii=False, indent=2))


def check(cfg_path, as_json):
    """Drift findings on stdout; exit status 1 if one is a warning (for CI)."""
    cfg = load_config(cfg_path)
    findings = collect(cfg, (cfg["base"] / cfg["repo"]).resolve())["findings"]
    if as_json:
        print(json.dumps(findings, ensure_ascii=False, indent=2))
    else:
        for f in findings:
            where = f"{f['file']}:{f['line']}" if f["file"] else "node_capacity"
            sev = "ok" if "accepted" in f else f["severity"]
            print(f"{sev:<5} {f['kind']:<19} {where}  {f['msg'].format(**f['vars'])}" + (f"  (accepted: {f['accepted']})" if "accepted" in f else ""))
        n = sum(f["severity"] == "warn" and "accepted" not in f for f in findings)
        a = sum("accepted" in f for f in findings)
        print(f"cairn-iac: {n} warnings, {len(findings) - n - a} notes, {a} accepted", file=sys.stderr)
    return 1 if any(f["severity"] == "warn" and "accepted" not in f for f in findings) else 0


def escape(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------- edits: text-level changes on the repo files, checked by parsing the result again ----------

class Refused(Exception):
    """An edit or request refused; args: an English message template (translated by the page) and its values."""
    def __init__(self, msg, **v):
        super().__init__(msg)
        self.msg, self.v = msg, v


NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
FIELDS = {"cores": ("cores",), "memory": ("memory", "dedicated"), "disk": ("disk_size", "size")}
LIMITS = {"cores": (1, 512), "memory": (16, 4 << 20), "disk": (1, 1 << 17)}


def name_ok(s, what):
    if not isinstance(s, str) or not NAME.match(s):
        raise Refused("Invalid {what}: {value}", what=what, value=str(s)[:64])
    return s


def edit_block(text, line, fn):
    """Replace the top-level block starting at `line` by fn(body)."""
    lines = text.splitlines(keepends=True)
    for _, l, body in blocks(text):
        if l == line:
            nl = "\r\n" if lines[line - 1].endswith("\r\n") else "\n"
            lines[line - 1:line - 1 + body.count("\n") + 1] = [fn(body).replace("\n", nl) + nl]
            return "".join(lines)
    raise Refused("No block at line {line}: the file changed, reload the page", line=line)


def set_resources(body, values, grow_only=True):
    done = []
    for f, v in values.items():
        if v in (None, ""):
            continue
        try:
            v = int(v)
        except (TypeError, ValueError):
            raise Refused("Invalid {what}: {value}", what=f, value=str(v)[:20])
        lo, hi = LIMITS[f]
        if not lo <= v <= hi:
            raise Refused("{what} must be between {lo} and {hi}", what=f, lo=lo, hi=hi)
        for k in FIELDS[f]:
            m = re.search(rf'^(\s*{k}\s*=\s*)("?)(\d+)\2[ \t]*(#.*)?$', body, re.M)
            if m:
                break
        else:
            raise Refused("No literal value for {what} in the block (variable?): edit it in the file", what=f)
        old = int(m.group(3))
        if f == "disk" and v < old and grow_only:
            raise Refused("A disk cannot shrink ({old} → {new} GB)", old=old, new=v)
        if v != old:
            body = body[:m.start(3)] + str(v) + body[m.end(3):]
            done.append(f"{f} {old} -> {v}")
    return body, done


def check_rule(r):
    d, proto, port, addr, com = (str(r.get(k) or "").strip() for k in ("dir", "proto", "dport", "addr", "comment"))
    if d not in ("in", "out"):
        raise Refused("Invalid {what}: {value}", what="direction", value=d)
    if proto not in ("tcp", "udp", "icmp"):
        raise Refused("Invalid {what}: {value}", what="protocol", value=proto)
    if proto == "icmp":
        port = ""
    elif not re.fullmatch(r"\d{1,5}([:-]\d{1,5})?(,\d{1,5}([:-]\d{1,5})?)*", port) or any(int(p) > 65535 for p in re.split(r"[:,-]", port)):
        raise Refused("Invalid {what}: {value}", what="port", value=port[:20])
    if addr:
        try:
            addr = str(ipaddress.ip_network(addr, strict=False)) if "/" in addr else str(ipaddress.ip_address(addr))
        except ValueError:
            raise Refused("Invalid {what}: {value}", what="address", value=addr[:50])
    if not com or len(com) > 200 or re.search(r'["\\\r\n]|\$\{|%\{', com):
        raise Refused("The comment is required, 200 characters at most, without quotes or backslashes")
    return d, proto, port, addr, com


def fw_add(body, rule, lists):
    d, proto, port, addr, com = check_rule(rule)
    fields = [("comment", com), ("proto", proto), ("dport", port), ("dest" if d == "out" else "source", addr)]
    fields = [(k, v) for k, v in fields if v]
    head = body[:body.rindex("}")]
    if body.startswith(f'resource "{FW_RESOURCE}"'):
        fields = [("type", d), ("action", "ACCEPT")] + fields
        w = max(len(k) for k, _ in fields)
        return head + "  rule {\n" + "".join(f'    {k.ljust(w)} = "{v}"\n' for k, v in fields) + "  }\n}"
    name = lists.get(d) or ""
    if not re.fullmatch(r"\w+_rules", name):
        raise Refused("Set the firewall list for {dir} rules in Settings", dir=d)
    obj = "{ " + ", ".join(f'{k} = "{v}"' for k, v in fields) + " },\n"
    m = re.search(rf'^  {name}\s*=\s*\[.*?^(  \])', body, re.S | re.M)
    if m:
        return body[:m.start(1)] + "    " + obj + body[m.start(1):]
    if re.search(rf'^  {name}\s*=', body, re.M):
        raise Refused("The list {name} is not written one rule per line: edit it in the file", name=name)
    return head + ("" if head.endswith("\n\n") else "\n") + f"  {name} = [\n    {obj}  ]\n}}"


def fw_del(body, i):
    rules = fw_rules(body)
    if not isinstance(i, int) or not 0 <= i < len(rules):
        raise Refused("No such rule: the file changed, reload the page")
    _, s, e = rules[i]
    ls = body.rfind("\n", 0, s) + 1
    le = body.find("\n", e)
    le = len(body) if le < 0 else le
    if body[ls:s].strip() or not re.fullmatch(r",?[ \t]*(#.*)?", body[e:le]):
        raise Refused("This rule shares its line with another: edit it in the file")
    return body[:ls] + body[le + 1:]


def indent(l):
    return len(l) - len(l.lstrip(" "))


def yaml_key(l):
    m = re.match(r"\s*([^\s#:][^:#]*?):(\s|$)", l)
    return m.group(1) if m else None


def sub_block(lines, i):
    """End (exclusive) of the YAML mapping entry at line i: following lines indented deeper, or blank."""
    j, ind = i + 1, indent(lines[i])
    while j < len(lines) and (not lines[j].strip() or indent(lines[j]) > ind):
        j += 1
    while j > i + 1 and not lines[j - 1].strip():
        j -= 1
    return j


def find_group(lines, group):
    for i, l in enumerate(lines):
        if yaml_key(l) == group and indent(l) > 0 and re.fullmatch(r"\s*[^:]+:\s*(#.*)?\s*", l):
            for j in range(i - 1, -1, -1):  # parent key must be `children`
                p = lines[j]
                if p.strip() and not p.lstrip().startswith("#") and indent(p) < indent(l):
                    if yaml_key(p) == "children":
                        return i
                    break
    raise Refused("Group {group} not found in the inventory, or not written as a block", group=group)


def hosts_line(lines, gi):
    end = sub_block(lines, gi)
    kids = [j for j in range(gi + 1, end) if lines[j].strip() and not lines[j].lstrip().startswith("#")]
    ci = indent(lines[kids[0]]) if kids else indent(lines[gi]) + 2
    for j in kids:
        if indent(lines[j]) == ci and yaml_key(lines[j]) == "hosts":
            if not re.fullmatch(r"\s*hosts:\s*(#.*)?\s*", lines[j]):
                raise Refused("The hosts of {group} are not written as a block: edit it in the file", group=yaml_key(lines[gi]))
            return j, ci
    return None, ci


def group_add(text, group, host, ip=""):
    name_ok(group, "group"), name_ok(host, "host")
    groups, direct, ips = read_inventory(text)
    if host in direct.get(group, []):
        raise Refused("{host} is already in {group}", host=host, group=group)
    lines = text.splitlines(keepends=True)
    nl = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    gi = find_group(lines, group)
    hi, ci = hosts_line(lines, gi)
    entry = []
    if hi is None:
        at, hind = gi + 1, ci + 2
        entry.append(" " * ci + "hosts:" + nl)
    else:
        end = sub_block(lines, hi)
        kids = [j for j in range(hi + 1, end) if lines[j].strip() and not lines[j].lstrip().startswith("#")]
        at, hind = end, indent(lines[kids[0]]) if kids else ci + 2
    if host in ips:
        entry.append(" " * hind + host + ":" + nl)
    else:  # a machine new to the inventory: give it its address
        ip = str(ipaddress.ip_address(ip)) if ip else ""
        entry.append(" " * hind + host + ":" + nl + (" " * (hind + 2) + f"ansible_host: {ip}" + nl if ip else ""))
    if at > 0 and not lines[at - 1].endswith("\n"):
        lines[at - 1] += nl
    lines[at:at] = entry
    out = "".join(lines)
    if host not in read_inventory(out)[1].get(group, []):
        raise Refused("The edit did not give the expected inventory: edit it in the file")
    return out


def group_del(text, group, host):
    name_ok(group, "group"), name_ok(host, "host")
    lines = text.splitlines(keepends=True)
    gi = find_group(lines, group)
    hi, _ = hosts_line(lines, gi)
    if hi is not None:
        for j in range(hi + 1, sub_block(lines, hi)):
            if yaml_key(lines[j]) == host and re.fullmatch(r"\s*[^:]+:\s*(null|~)?\s*(#.*)?\s*", lines[j]):
                if sub_block(lines, j) > j + 1:
                    raise Refused("{host} has variables in {group}: edit it in the file", host=host, group=group)
                out = "".join(lines[:j] + lines[j + 1:])
                if host in read_inventory(out)[1].get(group, []):
                    break
                return out
    raise Refused("{host} is not listed directly in {group}", host=host, group=group)


def play_spans(lines, plays):
    """(play, first line, end line exclusive) of each top-level play, 0-based; [] when the `- ` items and the parsed
    plays do not line up."""
    starts = [i for i, l in enumerate(lines) if re.match(r"-(\s|$)", l)]
    if not isinstance(plays, list) or len(starts) != len(plays):
        return []
    return [(p, s, e) for p, s, e in zip(plays, starts, starts[1:] + [len(lines)])]


def role_into_play(text, plays, host, role):
    """The role appended to the block-style `roles:` list of the first play whose hosts is exactly `host`; None if none."""
    lines = text.splitlines(keepends=True)
    for n, (p, s, e) in enumerate(play_spans(lines, plays)):
        if not (isinstance(p, dict) and str(p.get("hosts", "")).strip() == host and isinstance(p.get("roles"), list) and p["roles"]):
            continue
        ki = len(re.match(r"-\s*", lines[s]).group())  # indent of the play's keys
        ri = next((j for j in range(s + 1, e) if indent(lines[j]) == ki and re.fullmatch(r"\s*roles:\s*(#.*)?\s*", lines[j])), None)
        if ri is None:
            return None
        j, items = ri + 1, []
        while j < e and (not lines[j].strip() or lines[j].lstrip().startswith("#") or indent(lines[j]) > ki
                         or (indent(lines[j]) == ki and lines[j].lstrip().startswith("- "))):
            if lines[j].lstrip().startswith("- ") and (not items or indent(lines[j]) == indent(lines[items[0]])):
                items.append(j)
            j += 1
        while j > ri + 1 and (not lines[j - 1].strip() or lines[j - 1].lstrip().startswith("#")):
            j -= 1
        if not items:
            return None
        nl = "\r\n" if lines[ri].endswith("\r\n") else "\n"
        if not lines[j - 1].endswith("\n"):
            lines[j - 1] += nl
        lines.insert(j, " " * indent(lines[items[0]]) + f"- {role}" + nl)
        return "".join(lines), n
    return None


def role_add(text, host, role):
    """The role for the host: into a play that targets exactly that host, else a new play at the end."""
    name_ok(host, "host"), name_ok(role, "role")
    plays = yaml.safe_load(text) or []
    merged = role_into_play(text, plays, host, role) if isinstance(plays, list) else None
    if merged:
        out, n = merged
        new = yaml.safe_load(out)
        if isinstance(new, list) and len(new) == len(plays) and new[n].get("roles") == plays[n]["roles"] + [role] \
                and all(a == b for i, (a, b) in enumerate(zip(new, plays)) if i != n):
            return out
    out = text + ("" if not text or text.endswith("\n") else "\n") + f"\n- name: {role} ({host})\n  hosts: {host}\n  roles:\n    - {role}\n"
    new = yaml.safe_load(out)
    if not isinstance(new, list) or new[-1].get("roles") != [role]:
        raise Refused("The edit did not give the expected playbook: edit it in the file")
    return out


def playbook_edit(cfg, repo, pb, role, host):
    """(repo-relative playbook, old text, new text): the role given to the host in that playbook."""
    name_ok(pb, "playbook"), name_ok(role, "role")
    path = repo / cfg["playbooks"] / f"{pb}.yml"
    if not path.is_file():
        raise Refused("Unknown file: {file}", file=f"{pb}.yml")
    if not (repo / cfg["roles"] / role).is_dir():
        raise Refused("Unknown role: {role}", role=role)
    old = path.read_text(encoding="utf-8")
    return (pathlib.PurePosixPath(cfg["playbooks"]) / f"{pb}.yml").as_posix(), old, role_add(old, host, role)


# ---------- a new machine, copied from a model: its Tofu block, its guest firewall, its inventory groups ----------

GUEST_IDS = (100, 999999999)  # what Proxmox accepts as a guest id


def split_comment(line):
    """(code, comment) of an HCL line; a # or // inside a string is code."""
    q = False
    for i, c in enumerate(line):
        if c == '"' and line[i - 1:i] != "\\":
            q = not q
        elif not q and (c == "#" or line[i:i + 2] == "//"):
            return line[:i], line[i:]
    return line, ""


def words(*names):
    """A machine's names as words of HCL code, any case, `-` = `_`, also inside an identifier (`x_cloud_init`)."""
    alts = {"[-_]".join(map(re.escape, re.split(r"[-_]", key(n)))) for n in names if n}
    return re.compile(rf"(?<![A-Za-z0-9])({'|'.join(sorted(alts))})(?![A-Za-z0-9])", re.I)


def scrub(body, pat):
    """The block without the comments naming the model (a comment-only line goes, a trailing comment is cut)."""
    out = []
    for l in body.split("\n"):
        code, com = split_comment(l)
        if com and pat.search(com):
            if not code.strip():
                continue
            l = code.rstrip()
        out.append(l)
    return "\n".join(out)


def leftover(body, pat):
    """First line whose code (strings and comments aside) still names the model: a reference to its other resources."""
    for l in body.split("\n")[1:]:
        if pat.search(re.sub(r'"(?:[^"\\]|\\.)*"', '""', split_comment(l)[0])):
            return l.strip()
    return None


def set_lit(body, k, v, what=None):
    """The first literal `k = "…"` (or `k = 123` for an int v) of a block set to v; refused when not a literal."""
    q, inner = ('"', r'[^"$%\n]*') if isinstance(v, str) else ("", r"\d+")
    m = re.search(rf'^(\s*{k}\s*=\s*){q}({inner}){q}[ \t]*(#.*)?$', body, re.M)
    if not m:
        raise Refused("No literal value for {what} in the block (variable?): edit it in the file", what=what or k)
    return body[:m.start(2)] + str(v) + body[m.end(2):]


def fw_strip(body):
    """A firewall block without its own rules (and the comments among them): provider `rule` blocks, module lists."""
    body = re.sub(r'^  rule \{.*?\n  \}\n' if body.startswith(f'resource "{FW_RESOURCE}"') else r'^  \w+_rules\s*=\s*\[.*?^  \]\n|^  \w+_rules\s*=\s*\[\s*\]\n',
                  "", body, flags=re.S | re.M)
    body = "\n".join(l for l in body.split("\n") if not l.lstrip().startswith(("#", "//")))
    return re.sub(r"\n\n+(?=\}$)", "\n", re.sub(r"\n{3,}", "\n\n", body))


def append(text, block):
    nl = "\r\n" if "\r\n" in text else "\n"
    return (text.rstrip() + "\n\n" + block + "\n").replace("\r\n", "\n").replace("\n", nl)


def ip_used(repo, ip):
    """First `file:line` of the repository (tracked files) naming this address, None if none."""
    pat = r"(^|[^0-9A-Fa-f.:])" + re.escape(str(ip)).replace("\\.", "[.]") + r"([^0-9A-Fa-f]|$)"
    r = subprocess.run(["git", "-C", str(repo), "grep", "-n", "-I", "-E", "-e", pat, "--", "."], capture_output=True, encoding="utf-8", errors="replace")
    if r.returncode not in (0, 1):
        raise Refused("git {cmd}: {err}", cmd="grep", err=r.stderr.strip()[-400:])
    return ":".join(r.stdout.split(":", 2)[:2]) if r.stdout else None


def new_machine(op, cfg, repo):
    """A new machine from a model: its Tofu block (and guest firewall) copied at the end of their files with the new
    name, id, node, address and resources, the host added to inventory groups, a role optionally. Refused rather than
    guessed: every value it changes must be a literal of the model, and the result is parsed again."""
    tofu_dir = repo / cfg["tofu_dir"]
    machines, firewalls = read_tofu(tofu_dir, repo)
    model = next((m for m in machines if m["address"] == op.get("model")), None)
    if not model:
        raise Refused("Unknown machine: {name}", name=str(op.get("model"))[:64])
    name, host = name_ok(op.get("name"), "name"), name_ok(op.get("host"), "host")
    label = re.sub(r"[-.]", "_", key(name))
    if not re.match(r"[a-z_]", label):
        raise Refused("Invalid {what}: {value}", what="name", value=name)
    if key(host) != key(name):
        raise Refused("The inventory name must be the machine name ({name}), in any case, with - or _", name=name)
    desc = str(op.get("description") or "").strip()
    if not desc or len(desc) > 200 or re.search(r'["\\\r\n]|\$\{|%\{', desc):
        raise Refused("The description is required, 200 characters at most, without quotes or backslashes")
    inv_text = (repo / cfg["inventory"]).read_text(encoding="utf-8")
    groups, direct, ips = read_inventory(inv_text)
    taken = {key(m["name"]) for m in machines} | {key(h) for h in ips} | {key(f["name"]) for f in firewalls.values()}
    if key(name) in taken:
        raise Refused("{name} already exists in Tofu or in the inventory", name=name)
    texts = {}
    read = lambda rel: texts.get(rel) or (repo / rel).read_text(encoding="utf-8")
    all_blocks = [(rel, b) for tf in sorted(tofu_dir.glob("*.tf")) for rel in [tf.relative_to(repo).as_posix()] for b in blocks(read(rel))]
    labels = {(k, a) if k == "module" else (k, a, b) for _, ((k, a, b), _, _) in all_blocks}
    ids = {num(val(body, k)) for _, (_, _, body) in all_blocks for k in ("vm_id", "container_id")} - {None}
    try:
        vid = int(op.get("vm_id"))
    except (TypeError, ValueError):
        raise Refused("Invalid {what}: {value}", what="vm_id", value=str(op.get("vm_id"))[:20])
    if not GUEST_IDS[0] <= vid <= GUEST_IDS[1]:
        raise Refused("{what} must be between {lo} and {hi}", what="vm_id", lo=GUEST_IDS[0], hi=GUEST_IDS[1])
    if vid in ids:
        raise Refused("The id {id} is already used in Tofu", id=vid)
    nodes = {key(n): n for n in groups.get(cfg["node_group"], [])}
    nodes.update({key(m["node"]): m["node"] for m in machines if m["node"]})
    node = nodes.get(key(str(op.get("node") or "")))
    if not node:
        raise Refused("Unknown node: {node}", node=str(op.get("node"))[:64])
    # the address: same network, prefix length and gateway as the model, used nowhere in the repository
    body = model["code"]
    akey = "ip_address" if val(body, "ip_address") else "address"
    try:
        net = ipaddress.ip_interface(val(body, akey) or "").network
    except ValueError:
        raise Refused("The model has no literal address with a prefix length (DHCP, a variable?): pick another model")
    ip = ip_or_none(op.get("ip"))
    if not ip:
        raise Refused("Invalid {what}: {value}", what="address", value=str(op.get("ip"))[:50])
    gw = ip_or_none(val(body, "gateway"))
    if ip not in net or ip in (net.network_address, net.broadcast_address, gw):
        raise Refused("{ip} is not a free host address of {net}, the model's network", ip=str(ip), net=str(net))
    where = ip_used(repo, ip)
    if where:
        raise Refused("{ip} is already used in the repository ({where})", ip=str(ip), where=where)
    pat = words(model["address"].split(".")[-1], model["name"])
    a = "module." + label if model["address"].startswith("module.") else model["address"].split(".")[0] + "." + label
    if (("module", label) if a.startswith("module.") else ("resource", a.split(".")[0], label)) in labels:
        raise Refused("{name} already exists in Tofu or in the inventory", name=a)
    ref = re.compile(rf"(?<![\w.]){re.escape(model['address'])}(?![\w])")

    # the machine block
    b = re.sub(r'"[^"]+"(?= *\{$)', f'"{label}"', body.split("\n", 1)[0], count=1) + "\n" + body.split("\n", 1)[1]
    if val(b, "hostname") or val(b, "name"):
        b = set_lit(b, "hostname" if val(b, "hostname") else "name", name, "name")
    b = set_lit(set_lit(b, "vm_id", vid), "node_name", node, "node")
    b = set_lit(b, akey, f"{ip}/{net.prefixlen}", "address")
    if re.search(r"^\s*description\s*=", b, re.M):
        b = set_lit(b, "description", desc)
    b, _ = set_resources(b, {f: op.get(f) for f in FIELDS}, grow_only=False)
    b = re.sub(r'^(\s*tags\s*=\s*\[)([^\]\n]*)', lambda m: m[1] + re.sub(r'"([^"]*)"', lambda t: f'"{key(name)}"' if pat.fullmatch(t[1]) else t[0], m[2]), b, flags=re.M)
    b = scrub(ref.sub(a, b), pat)
    if leftover(b, pat):
        raise Refused("The model refers to its own resources ({line}): copy it in the file", line=leftover(b, pat)[:120])
    texts[model["file"]] = append(read(model["file"]), f"# {name}: {desc}\n{b}")
    targets = [a]

    # its guest firewall: the rules (or options and rules) block(s), with or without the model's own rules
    fw = firewalls.get(str(model["id"]))
    if fw:
        ats = [(fw["file"], fw["line"])] + ([tuple(fw["options"])] if fw["options"] and tuple(fw["options"]) != (fw["file"], fw["line"]) else [])
        for rel, line in ats:
            (k, x, y), body = next(((h, bd) for r, (h, l, bd) in all_blocks if r == rel and l == line))
            old_label = x if k == "module" else y
            new_label = re.sub(re.escape(model["address"].split(".")[-1]), label, old_label) if model["address"].split(".")[-1] in old_label else f"{label}_{old_label}"
            if ((k, new_label) if k == "module" else (k, x, new_label)) in labels:
                raise Refused("{name} already exists in Tofu or in the inventory", name=new_label)
            f = body.split("\n", 1)
            f = re.sub(r'"[^"]+"(?= *\{$)', f'"{new_label}"', f[0], count=1) + "\n" + f[1]
            f = set_lit(f, "container_id" if val(f, "container_id") else "vm_id", vid, "vm_id")
            if val(f, "node_name"):
                f = set_lit(f, "node_name", node, "node")
            f = re.sub(rf"(?<![\d.]){re.escape(model['ip'])}(?!\d)", str(ip), ref.sub(a, f)) if model["ip"] else ref.sub(a, f)
            if not op.get("rules"):
                f = fw_strip(f)
            f = scrub(f, pat)
            if leftover(f, pat):
                raise Refused("The model refers to its own resources ({line}): copy it in the file", line=leftover(f, pat)[:120])
            texts[rel] = append(read(rel), f"# {name}: guest firewall\n{f}")
            targets.append(f"module.{new_label}" if k == "module" else f"{x}.{new_label}")

    # the inventory: the address in the group where the model has its own, then the other groups
    raw = op.get("groups")
    gs = [name_ok(g, "group") for g in raw] if isinstance(raw, list) and len(raw) <= 50 else []
    if not gs:
        raise Refused("Pick at least one inventory group")
    for g in gs:
        if g not in groups or g in (cfg["node_group"], *bare_groups({**cfg, **repo_settings(cfg, repo)[0]})):
            raise Refused("Group {group} not found in the inventory, or not written as a block", group=g)
    home = host_group(inv_text, next((h for h in ips if key(h) == key(model["name"])), None))
    for g in sorted(gs, key=lambda g: g != home):
        inv_text = group_add(inv_text, g, host, str(ip))
    texts[cfg["inventory"]] = inv_text
    if op.get("playbook") or op.get("role"):
        rel, old, new = playbook_edit(cfg, repo, op.get("playbook"), op.get("role"), host)
        texts[rel] = new

    # parsed again: the new machine once in Tofu, its firewall once, the host once in the inventory with its address
    with tempfile.TemporaryDirectory() as tmp:
        t = pathlib.Path(tmp) / "tofu"
        t.mkdir()
        for tf in tofu_dir.glob("*.tf"):
            (t / tf.name).write_text(read(tf.relative_to(repo).as_posix()), encoding="utf-8")
        ms, fws = read_tofu(t, pathlib.Path(tmp))
    mine = [m for m in ms if key(m["name"]) == key(name) or m["id"] == vid]
    want = {f: str(op.get(f) or "").strip() or model[f] for f in FIELDS}
    _, d2, ips2 = read_inventory(inv_text)
    ok = len(ms) == len(machines) + 1 and len(mine) == 1 and (mine[0]["id"], mine[0]["node"], mine[0]["ip"]) == (vid, node, str(ip)) \
        and all(num(mine[0][f]) == num(want[f]) for f in FIELDS) and len(fws) == len(firewalls) + bool(fw) \
        and (not fw or len(fws[str(vid)]["rules"]) == (len(fw["rules"]) if op.get("rules") else 0)) \
        and ips2.get(host) == str(ip) and all(host in d2[g] for g in gs) and sum(key(h) == key(host) for h in ips2) == 1
    if not ok:
        raise Refused("The edit did not give the expected file: edit it in the file")
    # the host table (host_table with hosts:begin/end markers): written again from the new state, so the
    # not_in_host_table finding does not fail the pull request
    rcfg = {**cfg, **repo_settings(cfg, repo)[0]}
    ht = repo_rel(rcfg.get("host_table"))
    if ht and (repo / ht).is_file():
        g2 = read_inventory(inv_text)[0]
        nb = g2.get(cfg["node_group"], []), bare_hosts(rcfg, g2)
        merged = merge({"tofu": ms, "firewalls": fws, "ips": ips2, "descriptions": read_descriptions(inv_text),
                        "playbooks": {}, "groups": {}, "nodes": nb[0], "bare": nb[1]})
        new = put_host_table(read(ht), host_table(merged, *nb, read_descriptions(inv_text, "access"), cfg.get("lang")))
        if new is not None:
            texts[ht] = new
    kind = "LXC" if model["kind"] == "LXC" else "VM"
    files = [(rel, (repo / rel).read_text(encoding="utf-8"), new) for rel, new in texts.items()]
    return {"files": files, "message": f"{name}: new {kind} {vid} on {node}, {ip} (model {model['name']})", "targets": targets}


def host_group(text, host):
    """The group where an inventory host's own `ansible_host` is written, None if none."""
    if not host:
        return None
    inv = yaml.safe_load(text) or {}

    def walk(gs):
        for g, d in (gs or {}).items():
            if isinstance(((d or {}).get("hosts") or {}).get(host), dict) and "ansible_host" in d["hosts"][host]:
                return g
            r = walk((d or {}).get("children"))
            if r:
                return r
    return walk((inv.get("all") or inv).get("children"))


def apply(op, cfg, repo):
    """{files: [(repo-relative file, old text, new text)], message, targets (new Tofu addresses)} for one edit."""
    o = op.get("op")
    if o == "new_machine":
        return new_machine(op, cfg, repo)
    one = lambda rel, old, new, msg: {"files": [(rel, old, new)], "message": msg, "targets": []}
    if o in ("resources", "fw_add", "fw_del"):
        tofu = (repo / cfg["tofu_dir"]).resolve()
        rel = str(op.get("file") or "")
        path = (repo / rel).resolve()
        if path.parent != tofu or path.suffix != ".tf" or not path.is_file():
            raise Refused("Unknown file: {file}", file=rel[:100])
        line = op.get("line")
        if not isinstance(line, int):
            raise Refused("No block at line {line}: the file changed, reload the page", line=line)
        old = path.read_text(encoding="utf-8")
        label = str(op.get("name") or "")[:64]
        if o == "resources":
            done = []
            def fn(body):
                b, d = set_resources(body, {k: op.get(k) for k in FIELDS})
                done.extend(d)
                return b
            new = edit_block(old, line, fn)
            msg = f"{label}: {', '.join(done)}"
        elif o == "fw_add":
            new = edit_block(old, line, lambda b: fw_add(b, op.get("rule") or {}, cfg["firewall_lists"]))
            r = op.get("rule") or {}
            msg = f"{label}: firewall, allow {r.get('dir')} {r.get('proto')}/{r.get('dport') or '*'} ({r.get('comment')})"
        else:
            new = edit_block(old, line, lambda b: fw_del(b, op.get("index")))
            msg = f"{label}: firewall, remove rule ({str(op.get('comment') or '')[:80]})"
        # The edited block must still parse, with one rule more (in the asked direction) or less.
        before = {l: [d for d, _, _ in fw_rules(b)] for _, l, b in blocks(old)}
        after = {l: [d for d, _, _ in fw_rules(b)] for _, l, b in blocks(new)}
        d = (op.get("rule") or {}).get("dir")
        ok = {"resources": lambda a, b: a == b, "fw_del": lambda a, b: len(a) == len(b) - 1,
              "fw_add": lambda a, b: a.count(d) == b.count(d) + 1 and len(a) == len(b) + 1}[o]
        if len(before) != len(after) or line not in after or not ok(after[line], before.get(line, [])):
            raise Refused("The edit did not give the expected file: edit it in the file")
        return one(rel, old, new, msg)
    if o in ("group_add", "group_del"):
        rel, path = cfg["inventory"], repo / cfg["inventory"]
        old = path.read_text(encoding="utf-8")
        host, group = op.get("host"), op.get("group")
        if o == "group_add":
            return one(rel, old, group_add(old, group, host, op.get("ip") or ""), f"inventory: add {host} to {group}")
        return one(rel, old, group_del(old, group, host), f"inventory: remove {host} from {group}")
    if o == "accept":
        fid, reason = str(op.get("id") or ""), op.get("reason")
        rel = str(cfg.get("repo_settings") or "")
        if not rel or rel.startswith(("/", "\\")) or ".." in pathlib.PurePosixPath(rel).parts or not rel.endswith(".json"):
            raise Refused("No settings file in the repository (Settings: repo_settings)")
        if not FINDING_ID.fullmatch(fid):
            raise Refused("Invalid {what}: {value}", what="finding", value=fid[:60])
        old, data = json_object(repo, rel)
        acc = dict(data.get("accepted_findings") or {})
        if reason is None:
            if fid not in acc:
                raise Refused("Nothing changes")
            del acc[fid]
            msg = f"drift: stop accepting {fid}"
        else:
            reason = str(reason).strip()
            if not reason or len(reason) > 200 or "\n" in reason:
                raise Refused("A reason is required (200 characters at most) to accept a drift finding")
            acc[fid] = reason
            msg = f"drift: accept {fid} ({reason})"
        data["accepted_findings"] = dict(sorted(acc.items()))
        return one(rel, old, json.dumps(data, ensure_ascii=False, indent=2) + "\n", msg)
    if o in ("automerge", "automerge_exclude"):
        return automerge_edit(op, cfg, repo)
    if o == "role_add":
        pb, role, host = op.get("playbook"), op.get("role"), op.get("host")
        return one(*playbook_edit(cfg, repo, pb, role, host), f"{pb}: apply {role} to {host}")
    raise Refused("Unknown edit: {op}", op=str(o)[:20])


def span(repo, rel, line):
    """First and last line of the top-level block starting at `line` in a repo file, None if gone."""
    try:
        text = (repo / rel).read_text(encoding="utf-8")
    except OSError:
        return None
    return next(((l, l + body.count("\n")) for _, l, body in blocks(text) if l == line), None)


# Fields split by 0x02/0x03, not 0x1e/0x1f: Python treats those as whitespace and line breaks.
LOG = "--format=%x02%H%x03%ct%x03%cs%x03%an%x03%s"


def history(git, repo, data, m, cfg, cap=15):
    """Latest commits touching a machine: its Tofu block, firewall block(s) and inventory entries (git log -L), and
    inventory or playbook changes whose lines name its host (git log -G). git(*args) runs git in the repo, returns stdout.
    A commit on the shallow clone's boundary is not listed: `truncated`, history not fetched before `since`."""
    queries = []
    tf = next((x for x in data["tofu"] if m["tofu"] and x["address"] == m["tofu"]["address"]), None)
    if tf:
        queries.append(("tofu", ["-L", f"{tf['line']},{tf['line'] + tf['code'].count(chr(10))}:{tf['file']}"]))
    fw = data["firewalls"].get(m["firewall"]) if m["firewall"] is not None else None
    for at in {(fw["file"], fw["line"]), tuple(fw["options"] or (fw["file"], fw["line"]))} if fw else ():
        sp = span(repo, *at)
        if sp:
            queries.append(("firewall", ["-L", f"{sp[0]},{sp[1]}:{at[0]}"]))
    if m["host"]:
        # its entries in the inventory (the host key and its variables), then any line naming it (membership, plays)
        lines = (repo / cfg["inventory"]).read_text(encoding="utf-8").splitlines()
        for i, l in enumerate(lines):
            if yaml_key(l) == m["host"] and indent(l) > 0:
                queries.append(("inventory", ["-L", f"{i + 1},{sub_block(lines, i)}:{cfg['inventory']}"]))
        # the plays aimed at exactly that host (a role added to one changes no line naming it)
        for f in sorted((repo / cfg["playbooks"]).glob("*.yml")):
            lines = f.read_text(encoding="utf-8").splitlines(keepends=True)
            try:
                plays = yaml.safe_load("".join(lines))
            except yaml.YAMLError:
                continue
            for p, s, e in play_spans(lines, plays):
                while e > s + 1 and not lines[e - 1].strip():
                    e -= 1
                if isinstance(p, dict) and str(p.get("hosts", "")).strip() == m["host"]:
                    queries.append(("playbook", ["-L", f"{s + 1},{e}:{f.relative_to(repo).as_posix()}"]))
        word = "[^A-Za-z0-9_.-]"
        queries.append(("inventory", ["-G", f"(^|{word}){m['host'].replace('.', '[.]')}($|{word})", "--",
                                      cfg["inventory"], cfg["playbooks"]]))
    shallow = (repo / git("rev-parse", "--git-path", "shallow")).resolve()
    cut = set(shallow.read_text().split()) if shallow.is_file() else set()
    found = {}
    for what, args in queries:
        for l in git("log", "-s", "-n", str(cap), LOG, *args).splitlines():
            if l.startswith("\x02"):
                sha, ct, date, author, subject = l[1:].split("\x03", 4)
                c = found.setdefault(sha, {"sha": sha, "short": sha[:8], "time": int(ct), "date": date, "author": author,
                                           "subject": subject[:200], "what": [], "cut": sha in cut})
                if what not in c["what"]:
                    c["what"].append(what)
    commits = sorted(found.values(), key=lambda c: -c["time"])[:cap]
    # The boundary commit holds every line older than the clone: shown as the cut, not as a change.
    edge = next((c for c in commits if c.pop("cut")), None)
    return {"commits": [c for c in commits if c["sha"] != (edge or {}).get("sha")], "truncated": edge is not None,
            "since": edge and edge["date"], "shallow": bool(cut), "depth": depth(cfg["git"])}


def depth(g):
    """Clone depth from the git settings (an int, or a string from an old settings file)."""
    return int(g.get("depth") or 0) or DEFAULTS["git"]["depth"]


def agit_push(branch, topic, text, who):
    """git push arguments opening a Forgejo/Gitea AGit pull request: title = the commit subject, description = who
    proposed it and the commit body. Push options cannot hold a newline: the description is one line."""
    subject, _, body = text.strip().partition("\n")
    desc = " ".join(f"Proposed by {who} from Cairn IaC. {body}".split())[:2000]
    return ["push", "origin", f"HEAD:refs/for/{branch}", "-o", f"topic={topic}", "-o", f"title={subject.strip()[:200]}",
            "-o", f"description={desc}"]


# ---------- server: the page, edits committed and pushed to Git, Settings ----------

class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.data = (cfg["base"] / cfg["data_dir"]).resolve()
        self.data.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.data / "settings.json"
        if not self.settings_file.exists():
            self.save_settings({k: cfg[k] for k in SETTINGS})
        self.key = (cfg["base"] / cfg["ssh_key"]).resolve() if cfg["ssh_key"] else self.data / "id_ed25519"
        if not cfg["ssh_key"] and not self.key.exists() and shutil.which("ssh-keygen"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "cairn-iac", "-f", str(self.key)], check=True)
        self.lock = threading.Lock()  # ponytail: one lock for sync, edits and page builds; fine for a handful of users
        self.synced, self.sync_error, self.cache, self.hist = 0.0, "", (None, None), {}
        self.prs = (0.0, None)  # (time, last answer of updates())
        self.proxies = [ipaddress.ip_network(p, strict=False) for p in cfg["trusted_proxies"]]
        self.token = (cfg["base"] / cfg["summary_token_file"]).read_text().strip() if cfg.get("summary_token_file") else ""
        if self.token and len(self.token) < 32:
            sys.exit("cairn-iac: summary_token_file: token shorter than 32 characters")
        self.export_token = (cfg["base"] / cfg["export_token_file"]).read_text().strip() if cfg.get("export_token_file") else ""
        if self.export_token and len(self.export_token) < 32:
            sys.exit("cairn-iac: export_token_file: token shorter than 32 characters")

    def settings(self):
        s = json.loads(self.settings_file.read_text(encoding="utf-8"))
        out = {**DEFAULTS, **{k: s[k] for k in SETTINGS if k in s}}
        for k in ("git", "firewall_lists"):
            out[k] = {**DEFAULTS[k], **(s.get(k) or {})}
        return out

    def save_settings(self, s):
        tmp = self.settings_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.settings_file)

    def repo(self, s):
        return self.data / "repo" if s["git"]["url"] else (self.cfg["base"] / self.cfg["repo"]).resolve()

    def git(self, repo, *args, timeout=60, output=False):
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        if self.key.exists():
            env["GIT_SSH_COMMAND"] = (f"ssh -i {self.key} -o IdentitiesOnly=yes -o BatchMode=yes "
                                      f"-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={self.data / 'known_hosts'}")
        r = subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
        if r.returncode:
            raise Refused("git {cmd}: {err}", cmd=args[0], err=(r.stderr or r.stdout).strip()[-400:])
        return (r.stdout + r.stderr) if output else r.stdout.strip()

    def sync(self, s, force=False):
        """Own clone of the remote, reset to the remote branch at most every 30 s (or now when forced)."""
        g = s["git"]
        if not g["url"] or (not force and time.time() - self.synced < 30):
            return
        repo = self.data / "repo"
        try:
            if not (repo / ".git").exists():
                shutil.rmtree(repo, ignore_errors=True)
                self.git(self.data, "clone", "-q", "--depth", str(depth(g)), "--branch", g["branch"], "--", g["url"], str(repo), timeout=300)
            else:
                self.git(repo, "remote", "set-url", "origin", g["url"])
                self.git(repo, "fetch", "-q", "--depth", str(depth(g)), "origin", g["branch"], timeout=120)
                self.git(repo, "reset", "-q", "--hard", "FETCH_HEAD")
                self.git(repo, "clean", "-qfd")
            self.synced, self.sync_error = time.time(), ""
        except (Refused, subprocess.TimeoutExpired) as e:
            self.synced, self.sync_error = time.time(), getattr(e, "v", {}).get("err") or str(e)

    def head(self, repo):
        try:
            return self.git(repo, "rev-parse", "HEAD")
        except (Refused, OSError):
            return ""

    def user(self, h):
        """User name, or None when the request does not come the way the config allows."""
        peer = ipaddress.ip_address(h.client_address[0])
        if not self.proxies:
            return "local" if peer.is_loopback else None
        if not any(peer in n for n in self.proxies):
            return None
        user = h.headers.get(self.cfg["user_header"], "").strip()
        groups = [g.strip() for g in h.headers.get(self.cfg["groups_header"], "").split(",")]
        ok = not self.cfg["require_groups"] or any(g in self.cfg["require_groups"] for g in groups)
        return user if user and ok and "\n" not in user else None

    def model(self, s, repo, rev):
        """(stamp, collected model) at this commit and these settings; stamp None on error (caller holds the lock)."""
        gn, ls = self.cfg.get("guest_nodes_file"), self.cfg.get("live_schedules_file")
        mt = lambda p: os.path.getmtime(p) if p and os.path.exists(p) else 0
        # the hour is in the stamp: the Calendar shows the 7 days from today and the live file's age
        stamp = (rev, self.settings_file.stat().st_mtime, mt(gn), guest_nodes_stale(gn), mt(ls), time.strftime("%Y-%m-%d %H"))
        if self.cache[0] != stamp or not rev:
            try:
                self.cache = (stamp, collect({**s, "guest_nodes_file": gn, "live_schedules_file": ls}, repo))
            except (OSError, yaml.YAMLError) as e:  # no clone yet, wrong paths: the Settings page stays reachable
                self.cache = (None, {**collect_empty(s), "error": str(e)})
        return self.cache

    def page(self, user):
        with self.lock:
            s = self.settings()
            self.sync(s)
            repo = self.repo(s)
            rev = self.head(repo)
            data = dict(self.model(s, repo, rev)[1])
        pub = pathlib.Path(f"{self.key}.pub")
        data["server"] = {
            "user": user, "rev": rev, "edit": not self.cfg["read_only"], "settings": {k: s[k] for k in SETTINGS},
            "key": pub.read_text().strip() if pub.exists() else "", "sync_error": self.sync_error,
            "synced": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.synced)) if self.synced else "",
        }
        return render(data)

    def summary(self):
        """Read-only figures for dashboards (Homepage): machines, drift warnings and notes, commit, sync state."""
        with self.lock:
            s = self.settings()
            self.sync(s)
            repo = self.repo(s)
            rev = self.head(repo)
            data = self.model(s, repo, rev)[1]
        warn = sum(f["severity"] == "warn" for f in data["findings"])
        return {"machines": len(data["machines"]), "firewalls": len(data["firewalls"]), "roles": len(data["roles"]),
                "warnings": warn, "notes": len(data["findings"]) - warn, "rev": rev[:7],
                "error": data.get("error", "") or self.sync_error}

    def export(self):
        """The model as --json prints it, for read-only aggregators."""
        with self.lock:
            s = self.settings()
            self.sync(s)
            repo = self.repo(s)
            data = self.model(s, repo, self.head(repo))[1]
        return {k: data.get(k) for k in EXPORT}

    def updates(self):
        """Open Renovate pull requests from the Git server's API, kept 60 s; {off: True} when no API is set."""
        c = self.cfg
        if not (c["forge_api"] and c["forge_repo"] and c["forge_token_file"]):
            return {"off": True, "prs": []}
        if self.prs[1] is not None and time.time() - self.prs[0] < 60:
            return self.prs[1]
        try:
            token = (c["base"] / c["forge_token_file"]).read_text().strip()
            ctx = ssl.create_default_context(cafile=str(c["base"] / c["forge_ca_file"]) if c["forge_ca_file"] else None)

            def get(path):
                req = urllib.request.Request(c["forge_api"].rstrip("/") + path, headers={"Authorization": f"token {token}", "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
                    return json.load(r)
            out = {"prs": renovate_prs(get, c["forge_repo"]), "error": ""}
        except (OSError, ValueError, ssl.SSLError) as e:  # URLError is an OSError
            out = {"prs": [], "error": str(e)[:300]}
        self.prs = (time.time(), out)
        return out

    def history(self, k):
        """A machine's latest commits (see history()), cached per commit and settings."""
        with self.lock:
            s = self.settings()
            self.sync(s)
            repo = self.repo(s)
            stamp, data = self.model(s, repo, self.head(repo))
            if not stamp:
                raise Refused("Cannot read the repository: {err}", err=data.get("error", ""))
            if (stamp, k) not in self.hist:
                m = next((x for x in data["machines"] if x["key"] == k), None)
                if not m:
                    raise Refused("Unknown machine: {name}", name=str(k)[:64])
                self.hist = {x: v for x, v in self.hist.items() if x[0] == stamp}
                self.hist[stamp, k] = history(lambda *a: self.git(repo, *a), repo, data, m, s)
            return self.hist[stamp, k]

    def author(self, h, user):
        """(name, email) of the signed-in user, from the proxy headers, else made from the user name."""
        name = h.headers.get(self.cfg["name_header"], "").strip() if self.proxies else ""
        mail = h.headers.get(self.cfg["email_header"], "").strip() if self.proxies else ""
        name = name if name and not re.search(r"[<>\n]", name) else user
        mail = mail if re.fullmatch(r"[^<>\s@]+@[^<>\s@]+", mail) else f"{user}@cairn-iac"
        return name, mail

    def edit(self, h, user, op, commit):
        if self.cfg["read_only"]:
            raise Refused("Editing is turned off on this server")
        with self.lock:
            s = self.settings()
            self.sync(s, force=commit)
            repo = self.repo(s)
            if op.get("rev") != self.head(repo):
                raise Refused("The repository moved since the page was loaded: reload the page")
            r = apply(op, s, repo)
            files = [(rel, old, new) for rel, old, new in r["files"] if new != old]
            if not files:
                raise Refused("Nothing changes")
            rels = [rel for rel, _, _ in files]
            diff = "".join("".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{rel}", f"b/{rel}")) for rel, old, new in files)
            msg = s["git"]["commit_prefix"] + r["message"]
            if not commit:
                return {"ok": True, "file": ", ".join(rels), "files": rels, "diff": diff, "message": msg, "targets": r["targets"]}
            text = str(op.get("message") or msg).strip()
            if not text or len(text) > 2000 or "\0" in text:
                raise Refused("Invalid {what}: {value}", what="message", value=text[:40])
            for rel, _, new in files:
                (repo / rel).write_bytes(new.encode("utf-8"))
            g = s["git"]
            try:
                self.git(repo, "add", "--", *rels)
                self.git(repo, "-c", f"user.name={g['name']}", "-c", f"user.email={g['email']}",
                         "commit", "-q", "--author", "{} <{}>".format(*self.author(h, user)), "-m", text)
                sha = self.git(repo, "rev-parse", "--short", "HEAD")
                mode, ref, link = g.get("mode") or "push", g["branch"], ""
                if g["url"] and g["push"]:
                    topic = "cairn-iac/" + re.sub(r"[^A-Za-z0-9_.-]", "-", user)[:40] + time.strftime("-%Y%m%d-%H%M%S")
                    if mode == "agit":
                        name = self.author(h, user)[0]
                        out = self.git(repo, *agit_push(g["branch"], topic, text, name if name == user else f"{name} ({user})"),
                                       timeout=120, output=True)
                        ref = topic
                    elif mode == "branch":
                        out = self.git(repo, "push", "origin", f"HEAD:refs/heads/{topic}", timeout=120, output=True)
                        ref = topic
                    else:
                        out = self.git(repo, "push", "origin", f"HEAD:refs/heads/{g['branch']}", timeout=120, output=True)
                    # The Git server often prints the pull request (or "create one") link.
                    m = re.search(r"https?://\S+", out)
                    link = m.group(0) if m and mode != "push" else ""
                    if mode != "push":  # the edit waits in its pull request: back to the branch as it is
                        self.sync(s, force=True)
            except (Refused, subprocess.TimeoutExpired):
                # Nothing half done stays: back to the remote state (or the last commit, without a remote).
                if g["url"]:
                    self.sync(s, force=True)
                else:
                    self.git(repo, "checkout", "-q", "--", *rels)
                raise
            return {"ok": True, "commit": sha, "pushed": bool(g["url"] and g["push"]), "mode": mode, "ref": ref, "link": link, "targets": r["targets"]}

    def put_settings(self, new):
        if self.cfg["read_only"]:
            raise Refused("Editing is turned off on this server")
        cur = self.settings()
        out = {}
        for k in SETTINGS:
            v = new.get(k, cur[k])
            if k == "generic_playbooks":
                v = [name_ok(x, "playbook") for x in (v or [])]
            elif k == "required_roles":
                v = [name_ok(x, "role") for x in (v or [])]
            elif k == "bare_metal_group":
                v = [name_ok(x, "group") for x in v] if isinstance(v, list) else str(v or "")[:500]
            elif k == "vcpu_ratio":
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not 1 <= v <= 64:
                    raise Refused("Invalid {what}: {value}", what=k, value=str(v)[:20])
            elif k == "accepted_findings":
                if not isinstance(v, dict) or len(v) > 500 or not all(
                        isinstance(i, str) and re.fullmatch(r"[a-z_]+:[^\s]{1,200}", i) and isinstance(r, str) and 0 < len(r.strip()) <= 200 and "\n" not in r
                        for i, r in v.items()):
                    raise Refused("A reason is required (200 characters at most) to accept a drift finding")
                v = {i: r.strip() for i, r in v.items()}
            elif k == "node_capacity":
                ok = lambda x: isinstance(x, int) and not isinstance(x, bool) and 0 < x < 1 << 40
                if not isinstance(v, dict) or not all(isinstance(c, dict) and all(f in FIELDS and ok(x) for f, x in c.items()) for c in v.values()):
                    raise Refused("Invalid {what}: {value}", what=k, value=json.dumps(v)[:60])
                v = {name_ok(n, "node"): c for n, c in v.items() if c}
            elif k == "timezones":
                if not isinstance(v, dict) or len(v) > 200 or not all(isinstance(a, str) and isinstance(z, str) and re.fullmatch(r"[A-Za-z0-9_+./-]{1,64}", z) for a, z in v.items()):
                    raise Refused("Invalid {what}: {value}", what=k, value=json.dumps(v)[:60])
                v = {name_ok(a, "group") if a != "default" else a: z for a, z in v.items()}
            elif k in ("git", "firewall_lists", "workflow", "links", "note"):
                if v is not None and not isinstance(v, dict):
                    raise Refused("Invalid {what}: {value}", what=k, value=type(v).__name__)
                v = {a: (b if isinstance(b, bool) else str(b)[:500]) for a, b in (v or {}).items()} if v is not None else None
            else:
                v = str(v or "")[:500]
            if k == "schedules_file" and v and (v.startswith(("/", "\\")) or ".." in pathlib.PurePosixPath(v).parts or not v.endswith((".yml", ".yaml"))):
                raise Refused("Invalid {what}: {value}", what=k, value=v)
            if k in ("repo_settings", "renovate_file") and v and (v.startswith(("/", "\\")) or ".." in pathlib.PurePosixPath(v).parts or not v.endswith(".json")):
                raise Refused("Invalid {what}: {value}", what=k, value=v)
            if k in ("tofu_dir", "inventory", "playbooks", "roles") and (not v or v.startswith(("/", "\\")) or ".." in pathlib.PurePosixPath(v).parts):
                raise Refused("Invalid {what}: {value}", what=k, value=v)
            out[k] = v
        g = out["git"] = {**DEFAULTS["git"], **out["git"]}
        if g["url"].startswith("-") or not re.fullmatch(r"[A-Za-z0-9._/-]+", g["branch"]) or g["branch"].startswith("-"):
            raise Refused("Invalid {what}: {value}", what="git", value=(g["url"] or g["branch"])[:80])
        if not str(g["depth"]).isdigit() or not 1 <= int(g["depth"]) <= 100000:
            raise Refused("Invalid {what}: {value}", what="git depth", value=str(g["depth"])[:20])
        g["depth"] = int(g["depth"])
        if g.get("mode") not in ("push", "branch", "agit"):
            raise Refused("Invalid {what}: {value}", what="git mode", value=str(g.get("mode"))[:20])
        for k in ("name", "email"):
            if not g[k] or re.search(r"[<>\n]", g[k]):
                raise Refused("Invalid {what}: {value}", what=f"git {k}", value=g[k][:40])
        with self.lock:
            if g["url"] != cur["git"]["url"]:
                shutil.rmtree(self.data / "repo", ignore_errors=True)
            self.save_settings(out)
            self.synced = 0
            self.sync(self.settings(), force=True)
        return {"ok": True, "sync_error": self.sync_error}

    def test_git(self):
        s = self.settings()
        if not s["git"]["url"]:
            raise Refused("No Git remote set")
        self.git(self.data, "ls-remote", "--heads", "--", s["git"]["url"], s["git"]["branch"], timeout=30)
        return {"ok": True}


CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def serve(cfg):
    app = App(cfg)

    class H(http.server.BaseHTTPRequestHandler):
        server_version, sys_version = "cairn-iac", ""

        def send(self, code, body, ctype="application/json"):
            b = body if isinstance(body, bytes) else body.encode("utf-8") if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            for k, v in (("Content-Type", ctype if isinstance(body, bytes) else f"{ctype}; charset=utf-8"), ("Content-Length", str(len(b))), ("Cache-Control", "no-store"),
                         ("Content-Security-Policy", CSP), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path == "/healthz":
                return self.send(200, "ok\n", "text/plain")
            if self.path.split("?")[0] == "/favicon.ico":
                return self.send(200, favicon(), "image/png")
            if self.path == "/api/summary" and app.token and hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {app.token}"):
                return self.send(200, app.summary())
            if self.path in ("/api/export", "/api/schedule") and app.export_token and hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {app.export_token}"):
                return self.send(200, app.export() if self.path == "/api/export" else app.export()["schedule"])
            user = app.user(self)
            if not user:
                return self.send(403, "access denied\n", "text/plain")
            if self.path.startswith("/api/history?"):
                try:
                    return self.send(200, app.history(urllib.parse.parse_qs(self.path.split("?", 1)[1]).get("machine", [""])[0]))
                except Refused as e:
                    return self.send(409, {"error": e.msg, "vars": e.v})
                except subprocess.TimeoutExpired:
                    return self.send(504, {"error": "Git did not answer in time"})
            if self.path == "/api/schedule":
                return self.send(200, app.export()["schedule"])
            if self.path == "/api/updates":
                return self.send(200, app.updates())
            if self.path.split("?")[0] != "/":
                return self.send(404, "not found\n", "text/plain")
            self.send(200, app.page(user), "text/html")

        def do_POST(self):
            user = app.user(self)
            if not user:
                return self.send(403, {"error": "Access denied"})
            # CSRF: JSON only (a cross-site form cannot send it without a preflight, never answered), same origin.
            origin = self.headers.get("Origin", "")
            if not self.headers.get("Content-Type", "").startswith("application/json") or \
                    (origin and origin.split("://")[-1] != self.headers.get("Host", "")):
                return self.send(400, {"error": "Invalid request"})
            n = int(self.headers.get("Content-Length") or 0)
            if n > 65536:
                return self.send(413, {"error": "Invalid request"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.send(400, {"error": "Invalid request"})
            try:
                if self.path == "/api/preview":
                    out = app.edit(self, user, body, False)
                elif self.path == "/api/commit":
                    out = app.edit(self, user, body, True)
                elif self.path == "/api/settings":
                    out = app.put_settings(body)
                elif self.path == "/api/git-test":
                    out = app.test_git()
                else:
                    return self.send(404, {"error": "Not found"})
                print(f"cairn-iac: {user} {self.path} {body.get('op', '')}", file=sys.stderr)
                self.send(200, out)
            except Refused as e:
                self.send(409, {"error": e.msg, "vars": e.v})
            except subprocess.TimeoutExpired:
                self.send(504, {"error": "Git did not answer in time"})

        def log_message(self, fmt, *args):
            pass

    host, _, port = cfg["listen"].rpartition(":")
    srv = http.server.ThreadingHTTPServer((host.strip("[]") or "0.0.0.0", int(port)), H)
    print(f"cairn-iac: serving on {cfg['listen']}, data in {app.data}", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-c", "--config", type=pathlib.Path, help="JSON config (default: none, current directory is the repo)")
    ap.add_argument("-o", "--output", type=pathlib.Path, default=pathlib.Path("iac.html"))
    ap.add_argument("--serve", action="store_true", help="serve the page with editing (see README, Server)")
    ap.add_argument("--check", action="store_true", help="print the drift findings, exit 1 if one is a warning (CI)")
    ap.add_argument("--json", action="store_true", help="with --check: the findings as JSON; alone: the whole model as JSON")
    a = ap.parse_args()
    cfg_path = a.config.resolve() if a.config else None
    if a.check:
        sys.exit(check(cfg_path, a.json))
    if a.json:
        sys.exit(dump(cfg_path))
    serve(load_config(cfg_path)) if a.serve else build(cfg_path, a.output)
