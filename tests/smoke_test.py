"""
冒烟测试：在隔离的假主目录里跑一遍主要流程，不碰真实的 AI 目录和 Claude 配置。

用法：python -I tests/smoke_test.py [--plugins]
    --plugins  同时测试插件（需要本机有 claude 命令，使用临时 CLAUDE_CONFIG_DIR）
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

# 测试工作目录（放在下载目录，跑完可删）
WorkDir = Path.home() / "Downloads" / "skillmgr-test" / "run"
# 工具代码目录
AppDir = Path(__file__).resolve().parent.parent / "app"


def write_skill(root: Path, name: str, text: str = "body") -> None:
    """造一个最小 skill。

    :param root: skills 目录
    :param name: skill 名
    :param text: 正文
    """
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: >\n  test {name}\n  second line\n---\n{text}\n",
                                          encoding="utf-8")


def check(condition: bool, label: str) -> None:
    """断言并打印结果。

    :param condition: 条件
    :param label: 说明
    """
    print(("通过 " if condition else "失败 ") + label, flush=True)
    if not condition:
        sys.exit(1)


def row(service, skillId: str) -> dict:
    """取某个 skill 的状态行。

    :param service: SkillService
    :param skillId: skill 名
    :returns: 状态行，没有返回 None
    """
    return next((item for item in service.state()["skills"] if item["id"] == skillId), None)


def main() -> None:
    """跑测试。"""
    testPlugins = "--plugins" in sys.argv

    # 准备隔离环境：假主目录、假远程仓库
    if WorkDir.exists():
        shutil.rmtree(WorkDir, onexc=lambda f, p, e: (os.chmod(p, 0o777), f(p)))
    home = WorkDir / "home"
    remote = WorkDir / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
    write_skill(home / ".claude/skills", "alpha")
    write_skill(home / ".claude/skills", "beta")
    write_skill(home / ".codex/skills", "alpha")
    (home / ".codex/skills/.system").mkdir(parents=True)
    (home / ".gemini").mkdir()
    os.environ["SKILLMGR_HOME"] = str(home)
    os.environ["SKILLMGR_DATA"] = str(WorkDir / "data")
    os.environ["CLAUDE_CONFIG_DIR"] = str(WorkDir / "claude-cfg")
    sys.path.insert(0, str(AppDir))
    from service import SkillService, UserError

    service = SkillService()
    service.set_settings(str(remote), True)
    if not testPlugins:
        # 不测插件时让插件读取直接失败，避免调用真实 claude
        import plugins
        plugins.claude_exe = lambda: (_ for _ in ()).throw(plugins.PluginError("测试中跳过插件"))
    fake_claude_mcp()

    # 扫描：本机 skill 都识别为未上传，隐藏目录被忽略
    state = service.state()
    ids = [item["id"] for item in state["skills"]]
    check(ids == ["alpha", "beta"], f"扫描到本机 skill {ids}")
    check(not row(service, "alpha")["inCloud"], "alpha 显示未上传")
    check(row(service, "alpha")["description"] == "test alpha second line", "多行 description 解析")
    active = [agent["id"] for agent in state["agents"] if agent["active"]]
    check(set(active) == {"claude", "codex", "gemini"}, f"默认只勾本机已装的 AI {active}")

    # 关闭未上传的：必须询问
    check("needConfirm" in service.disable("beta"), "关闭未上传的 skill 会先询问")

    # 上传全部 -> 推送到假远程
    service.upload_all()
    check(row(service, "alpha")["inCloud"] and row(service, "beta")["inCloud"], "全部上传后都在云端")
    log = subprocess.run(["git", "--git-dir", str(remote), "log", "--oneline"], capture_output=True, text=True, encoding="utf-8").stdout
    check("上传 alpha" in log, "已推送到云端仓库")

    # 一键同步：装到通用目录（Codex/Gemini）和 Claude
    service.sync_all()
    check((home / ".agents/skills/alpha/SKILL.md").is_file(), "同步后通用目录里有 alpha")
    check(row(service, "alpha")["duplicate"], "检测到 ~/.codex/skills 旧目录重复")
    service.clean_duplicates()
    check(not (home / ".codex/skills/alpha").exists(), "清理重复删掉了旧目录里相同的副本")

    # 密钥拦截
    write_skill(home / ".claude/skills", "leaky", "key = sk-" + "a" * 30)
    try:
        service.upload("leaky")
        check(False, "含密钥的 skill 应被拦下")
    except UserError as error:
        check("密钥" in str(error) and "aaaa" not in str(error), "含密钥被拦下，且不回显密钥")
    service.disable("leaky", True)

    # 本机改动：指纹变化（界面靠它自动发现）；关闭时询问；上传后其他副本同步
    stamp = service.state()["stamp"]
    check(service.stamp() == stamp, "没有改动时指纹不变")
    if sys.platform == "win32":
        check(not service.watcher.fallback and len(service.watcher.roots) > 3, "用系统通知盯着各 AI 目录")
    (home / ".claude/skills/alpha/SKILL.md").write_text("---\nname: alpha\ndescription: changed\n---\nv2\n", encoding="utf-8")
    check(stamp_changed(service, stamp), "外面改了 skill，指纹跟着变")
    stamp = service.stamp()
    write_skill(home / ".agents/skills", "gamma")
    check(stamp_changed(service, stamp), "外面新建了 skill，指纹跟着变")
    shutil.rmtree(home / ".agents/skills/gamma")
    check(row(service, "alpha")["modified"], "本机改动被识别")
    check("needConfirm" in service.disable("alpha"), "有改动时关闭会先询问")
    service.upload("alpha")
    check(not row(service, "alpha")["modified"], "上传后所有副本一致")

    # 关闭 -> 本机删除，云端保留；启用 -> 装回
    service.disable("beta")
    check(not service._copies("beta"), "关闭后本机所有副本被删除")
    check(row(service, "beta")["inCloud"] and not row(service, "beta")["enabled"], "关闭后云端保留")
    service.enable("beta")
    check(len(service._copies("beta")) == 2, "启用后装回 Claude 和通用目录")

    # 分组
    service.group_add("生图")
    groupId = service.state()["groups"][0]["id"]
    service.edit("skill", "alpha", {"nameZh": "阿尔法", "note": "测试备注", "group": groupId})
    service.edit("skill", "beta", {"group": groupId})
    service.group_toggle(groupId, False)
    check(not row(service, "alpha")["enabled"] and not row(service, "beta")["enabled"], "整组关闭")
    service.group_toggle(groupId, True)
    check(row(service, "alpha")["enabled"] and row(service, "alpha")["nameZh"] == "阿尔法", "整组启用，中文名保留")
    test_mcp_rules(service, home, UserError)
    test_keys(service)
    test_export_all(service)
    test_cloud_backup(service)
    test_upload_pull(service)
    test_netproxy()
    test_runtime_skip()
    test_updater()
    test_diverge()
    service.push()

    # 换新电脑：新主目录 + 同一个远程，一键更新后全部装好
    newHome = WorkDir / "newhome"
    (newHome / ".claude").mkdir(parents=True)
    os.environ["SKILLMGR_HOME"] = str(newHome)
    os.environ["SKILLMGR_DATA"] = str(WorkDir / "data2")
    fresh = SkillService()
    fresh.set_settings(str(remote), True)
    fresh.update()
    check((newHome / ".claude/skills/alpha/SKILL.md").read_text(encoding="utf-8").endswith("v2\n"), "新电脑一键更新装回最新版")
    check(row(fresh, "alpha")["nameZh"] == "阿尔法", "新电脑上中文名和分组都在")
    newRules = (newHome / ".claude/CLAUDE.md").read_text(encoding="utf-8")
    check(newRules.startswith("# rules A\n") and "new line" in newRules, "新电脑一键更新写上全局规则")

    # 彻底删除
    check("needConfirm" in fresh.delete("beta"), "彻底删除会先询问")
    fresh.delete("beta", True)
    check(row(fresh, "beta") is None, "彻底删除后云端和本机都没了")

    # 首次引导：第三台电脑用「使用已有仓库」连接，自动下载云端内容
    os.environ["SKILLMGR_HOME"] = str(WorkDir / "home3")
    os.environ["SKILLMGR_DATA"] = str(WorkDir / "data3")
    (WorkDir / "home3" / ".claude").mkdir(parents=True)
    third = SkillService()
    check(not third.state()["config"]["onboarded"], "新电脑未连接时显示引导")
    third.connect(str(remote))
    check(row(third, "alpha") and row(third, "alpha")["inCloud"] and third.state()["config"]["onboarded"], "连接已有仓库后下载云端内容")

    # 首次引导：本机已有 skill，连接一个空仓库会把本机内容推上去
    emptyRemote = WorkDir / "empty.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(emptyRemote)], check=True, capture_output=True)
    os.environ["SKILLMGR_HOME"] = str(WorkDir / "home4")
    os.environ["SKILLMGR_DATA"] = str(WorkDir / "data4")
    write_skill(WorkDir / "home4" / ".claude" / "skills", "gamma")
    fourth = SkillService()
    fourth.upload("gamma")
    fourth.connect(str(emptyRemote))
    log = subprocess.run(["git", "--git-dir", str(emptyRemote), "log", "--oneline"], capture_output=True, text=True, encoding="utf-8").stdout
    check("gamma" in log, "连接空仓库后本机内容已推送")

    if testPlugins:
        test_plugins(fresh)
    print("全部通过")


def stamp_changed(service, old: str) -> bool:
    """系统通知是异步的，最多等 3 秒看指纹变没变。

    :param service: SkillService
    :param old: 原来的指纹
    :returns: 变了返回 True
    """
    for _ in range(30):
        if service.stamp() != old:
            return True
        time.sleep(0.1)
    return False


def fake_claude_mcp() -> None:
    """把 `claude mcp add-json/remove` 换成直接改测试目录里的 .claude.json，其他 claude 命令照旧。"""
    import mcp
    import plugins
    original = plugins.run_claude

    def run(*args):
        if args[0] != "mcp":
            return original(*args)
        path = mcp.claude_config_path()
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        servers = data.setdefault("mcpServers", {})
        if args[1] == "add-json":
            servers[args[2]] = json.loads(args[3])
        elif args[1] == "remove":
            servers.pop(args[2], None)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return ""

    plugins.run_claude = run


def mcp_row(service, mcpId: str) -> dict:
    """取某个 MCP 的状态行。

    :param service: SkillService
    :param mcpId: id
    :returns: 行，找不到返回 None
    """
    return next((item for item in service.state()["mcps"]["items"] if item["id"] == mcpId), None)


def test_mcp_rules(service, home: Path, UserError) -> None:
    """MCP 工具和全局规则：扫描、上传（密钥不上云）、同步、关闭、启用、规则导入和应用。

    :param service: SkillService
    :param home: 测试主目录
    :param UserError: 可预期错误类型
    """
    import tomllib
    secret = "secret-value-" + "9" * 8
    codexToml = home / ".codex/config.toml"
    codexToml.write_text('# 我的注释\nmodel = "gpt"\n\n[mcp_servers.demo]\ncommand = "demo.exe"\nargs = ["serve"]\n'
                         f'startup_timeout_sec = 30\n\n[mcp_servers.demo.env]\nAPI_KEY = "{secret}"\n\n'
                         '[mcp_servers.node_repl]\ncommand = "node"\n', encoding="utf-8")
    claudeJson = WorkDir / "claude-cfg/.claude.json"
    claudeJson.parent.mkdir(parents=True, exist_ok=True)
    claudeJson.write_text(json.dumps({"otherKey": 1, "mcpServers": {"Demo": {
        "type": "stdio", "command": "demo.exe", "args": ["serve"], "env": {"API_KEY": secret}}}}), encoding="utf-8")
    geminiJson = home / ".gemini/settings.json"
    geminiJson.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")

    item = mcp_row(service, "demo")
    check(item and not item["inCloud"] and len(item["copies"]) == 2, "扫描到 Claude 和 Codex 里的 MCP（大小写不同算同一个）")
    check(mcp_row(service, "node_repl") is None, "Codex 内部的 node_repl 不管理")
    check(item["missing"] == ["Gemini CLI"], f"MCP 缺 Gemini CLI {item['missing']}")
    check(secret not in json.dumps(item), "界面状态里不出现密钥值")
    check("needConfirm" in service.mcp_disable("demo"), "关闭未上传的 MCP 会先询问")

    service.mcp_upload("demo")
    manifestText = service.library.manifestPath.read_text(encoding="utf-8")
    check("demo.exe" in manifestText and secret not in manifestText, "MCP 上传到清单，密钥值没上传")
    check(mcp_row(service, "demo")["secretEnv"] == ["API_KEY"], "记下密钥名字")
    check(all(copy["state"] == "same" for copy in mcp_row(service, "demo")["copies"]), "上传后各 AI 配置一致")

    service.sync_all()
    gemini = json.loads(geminiJson.read_text(encoding="utf-8"))
    check(gemini["theme"] == "dark" and gemini["mcpServers"]["Demo"]["env"]["API_KEY"] == secret,
          "同步装到 Gemini，密钥值从本机补上，其他设置保留")

    codexToml.write_text(codexToml.read_text(encoding="utf-8").replace('["serve"]', '["serve", "-v"]'), encoding="utf-8")
    check(mcp_row(service, "demo")["modified"], "Codex 里的 MCP 改动被识别")
    check("needConfirm" in service.mcp_enable("demo"), "启用时覆盖本机改动会先询问")

    service.mcp_disable("demo", True)
    parsed = tomllib.loads(codexToml.read_text(encoding="utf-8"))
    check("demo" not in parsed["mcp_servers"] and "node_repl" in parsed["mcp_servers"] and parsed["model"] == "gpt",
          "关闭后从 Codex 删掉（连子表），其他配置保留")
    check("# 我的注释" in codexToml.read_text(encoding="utf-8"), "Codex 配置里的注释保留")
    check("Demo" not in json.loads(claudeJson.read_text(encoding="utf-8"))["mcpServers"], "关闭后从 Claude 删掉")
    closed = mcp_row(service, "demo")
    check(closed["inCloud"] and not closed["enabled"] and not closed["copies"], "关闭后云端保留")

    result = service.mcp_enable("demo")
    check("API_KEY" in result["message"], "本机没有密钥值时提示要手动填")
    parsed = tomllib.loads(codexToml.read_text(encoding="utf-8"))
    check(parsed["mcp_servers"]["Demo"]["args"] == ["serve"], "启用后写回 Codex")
    check(len(mcp_row(service, "demo")["copies"]) == 3, "启用后三个 AI 都有")
    check(list((WorkDir / "data/backups").glob("*-codex-config.toml")), "改 Codex 配置前做了备份")

    check("needConfirm" in service.mcp_delete("demo"), "彻底删除 MCP 会先询问")
    service.mcp_delete("demo", True)
    check(mcp_row(service, "demo") is None and "demo" not in service.library.load()["mcps"], "MCP 彻底删除")

    # 全局规则
    (home / ".claude/CLAUDE.md").write_text("# rules A\n", encoding="utf-8")
    (home / ".codex/AGENTS.md").write_bytes(b"# rules B\r\n")
    rules = service.state()["rules"]
    labels = {target["label"]: target["state"] for target in rules["targets"]}
    check(not rules["inCloud"] and labels.get("Claude Code") == "different" and "missing" in labels.values(),
          f"列出各 AI 的规则文件 {labels}")
    service.rules_import(str(home / ".claude/CLAUDE.md"))
    check(service.state()["rules"]["text"] == "# rules A\n", "从 Claude 导入规则正本")
    try:
        service.rules_save("token sk-" + "b" * 30)
        check(False, "含密钥的规则应被拦下")
    except UserError:
        check(service.state()["rules"]["text"] == "# rules A\n", "含密钥的规则被拦下，正本不变")
    service.sync_all()
    check((home / ".gemini/GEMINI.md").read_text(encoding="utf-8") == "# rules A\n", "同步给没有规则的 AI 写上")
    check((home / ".codex/AGENTS.md").read_bytes() == b"# rules B\r\n", "同步不覆盖已有的不同规则")
    check("needConfirm" in service.rules_apply(), "应用规则覆盖不同的文件前先询问")
    service.rules_apply(True)
    check((home / ".codex/AGENTS.md").read_bytes() == b"# rules A\n", "应用后 Codex 规则和正本一致")
    check(list((WorkDir / "data/backups").glob("*-rules-AGENTS.md")), "覆盖规则前做了备份")

    # dsh 的规则文件里有别家的内容：只管 Skillset 那一段，别的不动
    dshRules = home / ".dsh/AGENTS.md"
    dshRules.parent.mkdir()
    foreign = "<!-- OTHER:BEGIN -->\n别家的入口\n<!-- OTHER:END -->\n"
    dshRules.write_text(foreign, encoding="utf-8")
    dshState = {target["label"]: target["state"] for target in service.state()["rules"]["targets"]}
    check(dshState.get("DeepSeek 桌面端 (dsh)") == "missing", f"dsh 里还没有 Skillset 那一段 {dshState}")
    service.sync_all()
    written = dshRules.read_text(encoding="utf-8")
    check(written.startswith(foreign) and "# rules A" in written, "dsh 写进规则，别家内容原样保留")
    service.sync_all()
    check(dshRules.read_text(encoding="utf-8") == written, "再同步一次 dsh 文件不变")
    dshRules.write_text(written.replace("# rules A", "# rules A\nfrom dsh"), encoding="utf-8")
    service.sync_pull()
    check("from dsh" in service.state()["rules"]["text"] and foreign in dshRules.read_text(encoding="utf-8"),
          "在 dsh 里改的规则收进正本，别家内容仍在")


def test_keys(service) -> None:
    """密钥：保存、遮挡、加密落盘、命令行注入与自动换 key、备份、CSV 导入。"""
    from keystore import KeyStoreError
    bad, good = "sk-test-BAD-0000001111", "sk-test-GOOD-222223333"
    oldStamp = service.stamp()
    service.keys_save({"name": "Demo", "note": "测试", "env": "DEMO_KEY", "keys": [{"value": bad}, {"value": good, "label": "备用"}]})
    entry = service.keys_list()["entries"][0]
    check(entry["keys"][0]["masked"] == "••••1111" and "value" not in entry["keys"][0], "列表只露末 4 位")
    raw = service.keys.path.read_bytes()
    check(raw.startswith(b"SKK1") and bad.encode() not in raw, "密钥文件是加密的")
    check(stamp_changed(service, oldStamp), "密钥改动会被发现")
    check(service.state()["keys"] == {"count": 1, "failed": 0, "error": ""}, "状态里只有数量")
    check(service.keys_reveal(entry["id"], entry["keys"][1]["id"])["value"] == good, "显示明文")

    # 改顺序、改备注：只传 id 不传值，值保持不变
    service.keys_save({"id": entry["id"], "name": "Demo", "env": "DEMO_KEY",
                       "keys": [{"id": entry["keys"][1]["id"], "label": "改了"}, {"id": entry["keys"][0]["id"]}]})
    again = service.keys_list()["entries"][0]
    check(again["keys"][0]["label"] == "改了" and service.keys_reveal(entry["id"], again["keys"][0]["id"])["value"] == good,
          "调整顺序不丢值")
    service.keys_save({"id": entry["id"], "name": "Demo", "env": "DEMO_KEY",
                       "keys": [{"id": entry["keys"][0]["id"]}, {"id": entry["keys"][1]["id"]}]})
    # 新建时名字已存在：新 key 加到后面当备用；同一个 key 再加要提示
    merged = service.keys_save({"name": "demo", "env": "OTHER", "keys": [{"value": "sk-test-third-5555"}]})
    third = service.keys_list()["entries"][0]
    check("备用" in merged["message"] and len(third["keys"]) == 3 and third["env"] == "DEMO_KEY", "重名新建时加成备用 key")
    try:
        service.keys_save({"name": "Demo", "keys": [{"value": "sk-test-third-5555"}]})
        check(False, "重复的 key 要提示")
    except KeyStoreError:
        check(True, "重复的 key 要提示")
    # 弹窗里点「显示」后原样保存：值不变、状态不重置
    service.keys_save({"id": entry["id"], "name": "Demo", "env": "DEMO_KEY",
                       "keys": [{"id": key["id"], "value": service.keys_reveal(entry["id"], key["id"])["value"]}
                                for key in third["keys"][:2]]})
    check([key["id"] for key in service.keys_list()["entries"][0]["keys"]] == [key["id"] for key in third["keys"][:2]],
          "看过明文再保存不变")
    try:
        service.keys_save({"id": entry["id"], "name": "Other", "keys": [{"value": "x"}]})
        service.keys_save({"name": "Other2", "keys": [{"value": "y"}]})
        service.keys_save({"id": entry["id"], "name": "Other2", "keys": [{"value": "x"}]})
        check(False, "改名撞名要拒绝")
    except KeyStoreError:
        check(True, "改名撞名要拒绝")
    other2 = next(item for item in service.keys_list()["entries"] if item["name"] == "Other2")
    service.keys_delete(other2["id"], True)
    service.keys_save({"id": entry["id"], "name": "Demo", "env": "DEMO_KEY",
                       "keys": [{"value": bad}, {"value": good, "label": "备用"}]})

    # 命令行：第一个 key 认证失败，自动标失效、换第二个重跑；输出里的 key 被隐藏
    script = WorkDir / "fake_api.py"
    script.write_text("import os, sys\nkey = os.environ['DEMO_KEY']\nprint('key=' + key)\n"
                      f"sys.exit(print('401 Unauthorized', file=sys.stderr) or 1) if key == {bad!r} else print('ok')\n",
                      encoding="utf-8")
    utf8 = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    done = subprocess.run([sys.executable, str(AppDir / "keycli.py"), "run", "Demo", "--", sys.executable, str(script)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", env=utf8)
    output = done.stdout + done.stderr
    check(done.returncode == 0 and "ok" in done.stdout, "认证失败自动换下一个 key")
    check(bad not in output and good not in output and "key=***" in done.stdout, "命令行输出不露明文")
    marked = service.keys_list()["entries"][0]
    check(marked["keys"][0]["status"] == "failed" and "401" in marked["keys"][0]["reason"]
          and marked["activeId"] == marked["keys"][1]["id"], "失效的 key 标出来并记下原因")
    check(service.state()["keys"]["failed"] == 1, "侧栏能看到有失效的")
    listed = subprocess.run([sys.executable, str(AppDir / "keycli.py"), "list"], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", env=utf8).stdout
    check("Demo" in listed and "失效 1" in listed and good not in listed, "命令行列表不含明文")
    service.keys_mark(entry["id"], marked["keys"][0]["id"], False, "")
    check(service.keys_list()["entries"][0]["activeId"] == marked["keys"][0]["id"], "恢复后重新排在前面")

    # 备份：密码不对要拒绝；导回同名的跳过
    backupPath = Path(service.keys_export("password-123")["path"])
    check(backupPath.is_file() and good not in backupPath.read_text(encoding="utf-8"), "导出的备份是加密的")
    try:
        service.keys_import_backup(backupPath.read_text(encoding="utf-8"), "wrong-pass")
        check(False, "备份密码不对要拒绝")
    except KeyStoreError:
        check(True, "备份密码不对要拒绝")
    service.keys_delete(entry["id"], True)
    service.keys_import_backup(backupPath.read_text(encoding="utf-8"), "password-123")
    restored = service.keys_list()["entries"]
    check(len(restored) == 1 and len(restored[0]["keys"]) == 2, "从备份恢复")
    backupPath.unlink()

    # KeePassXC CSV：跳过模板和空密码
    csvText = ('"Group","Title","Username","Password","URL","Notes"\n'
               '"Root/API Keys","示例 - 复制我来新建","","x","",""\n'
               '"Root/API Keys","OpenAI","me","sk-openai-123456","","个人项目"\n'
               '"Root/API Keys","Empty","","","",""\n'
               '"Root","Demo","","dup-value-1","",""\n')
    result = service.keys_import_csv(csvText)
    names = [item["name"] for item in service.keys_list()["entries"]]
    check(names == ["Demo", "OpenAI"] and "跳过 1 条" in result["message"], "导入 KeePassXC CSV")
    # 命令行添加：管道传值，已有的加成备用，没有的新建；输出里不露明文
    addKey = lambda *args, value: subprocess.run(  # noqa: E731
        [sys.executable, str(AppDir / "keycli.py"), "add", *args], input=value, capture_output=True,
        text=True, encoding="utf-8", errors="replace")
    added = addKey("openai", "--label", "备用", value="sk-openai-backup-9999\n")
    added2 = addKey("Fresh", "--env", "FRESH_KEY", "--note", "新的", value="fresh-value-7777")
    byName = {item["name"]: item for item in service.keys_list()["entries"]}
    check(added.returncode == 0 and len(byName["OpenAI"]["keys"]) == 2 and byName["OpenAI"]["keys"][1]["label"] == "备用",
          "命令行添加备用 key")
    check(added2.returncode == 0 and byName["Fresh"]["env"] == "FRESH_KEY" and "sk-openai-backup" not in added.stderr,
          "命令行新建密钥且不露明文")
    check(addKey("Fresh", value="").returncode == 2, "没读到 key 时报错")
    check(service.keys_delete(entry["id"], False).get("needConfirm"), "删除前要确认")


def test_export_all(service) -> None:
    """一键导出：一个 zip 里有清单、skill 文件、规则、加密的密钥；明文 key 不出现，keys.json 能直接导回。"""
    import zipfile
    from keystore import KeyStore, KeyStoreError, unseal
    try:
        service.export_all("short")
        check(False, "导出密码太短时拒绝")
    except KeyStoreError:
        check(True, "导出密码太短时拒绝")
    path = Path(service.export_all("export-pass-123")["path"])
    state = service.state()
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        raw = b"".join(archive.read(name) for name in names)
        inventory = archive.read("清单.md").decode("utf-8")
        keysText = archive.read("keys.json").decode("utf-8")
    skillIds = {skill["id"] for skill in state["skills"]}
    check({"清单.md", "keys.json", "manifest.json"} <= set(names)
          and skillIds == {name.split("/")[1] for name in names if name.startswith("skills/")}, "导出包含清单、密钥和所有 skill")
    check(any(name.startswith("rules/") for name in names), "导出包含全局规则")
    values = [key["value"] for entry in service.keys.load() for key in entry["keys"]]
    check(values and not any(value.encode() in raw for value in values), "导出文件里没有明文 key")
    entries = service.keys_list()["entries"]
    check(all(entry["name"] in inventory for entry in entries) and all(i in inventory for i in skillIds), "清单列出密钥名和 skill")
    restored = json.loads(unseal(json.loads(keysText), "export-pass-123"))["entries"]
    check(len(restored) == len(entries), "keys.json 能用导出密码解开")
    other = KeyStore(WorkDir / "export-keys.dat")
    check(other.import_backup(keysText, "export-pass-123")[0] == len(entries), "keys.json 能用「导入备份」导回")


def test_cloud_backup(service) -> None:
    """备份到云端：本机独有的 skill 也被传上去，云端有加密密钥，下载核对后的 zip 和云端一致。"""
    import zipfile
    from keystore import unseal
    write_skill(Path(os.environ["SKILLMGR_HOME"]) / ".claude/skills", "local-only")
    result = service.cloud_backup("cloud-pass-123")
    path = Path(result["path"])
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        keysText = archive.read("keys/keys.json").decode("utf-8")
    check(path.is_file() and "skills/local-only/SKILL.md" in names and "manifest.json" in names, "备份后下载的 zip 含本机独有的 skill")
    check(not any(name.startswith(".git/") for name in names) and not list(path.parent.glob("skillset-cloud-check-*")),
          "zip 里没有 .git，临时下载已删")
    entries = json.loads(unseal(json.loads(keysText), "cloud-pass-123"))["entries"]
    check(len(entries) == len(service.keys.load()) and service.library.status()["ahead"] == 0, "云端密钥能解开，本机没有未推送的提交")


def test_upload_pull(service) -> None:
    """两个同步按钮：本机改动（skill、规则）都收进库不丢；路径存成占位符；密钥用同步密码加密合并。"""
    import json as _json
    from keystore import unseal
    home = Path(os.environ["SKILLMGR_HOME"])
    claudeSkills = home / ".claude/skills"
    write_skill(claudeSkills, "local-only", "edited here, tool at " + str(home) + "\\tools\\x.exe")
    (claudeSkills / "local-only" / "_work").mkdir()
    (claudeSkills / "local-only" / "_work" / "run.png").write_text("output")
    check("needPassword" in service.sync_upload(), "本机有密钥、还没设同步密码时先要密码")
    service.sync_upload("cloud-pass-123")
    master = service.library.skill_path("local-only")
    masterText = (master / "SKILL.md").read_text(encoding="utf-8")
    check("edited here" in masterText and not (master / "_work").exists(), "上传带上本机改动，不带 _work 产物")
    check("{{HOME}}\\tools\\x.exe" in masterText and str(home) not in masterText, f"库里的路径存成占位符 {masterText!r}")
    check(str(home) in (claudeSkills / "local-only" / "SKILL.md").read_text(encoding="utf-8"), "本机副本还是本机路径")
    check(not row(service, "local-only")["modified"] and service.library.status()["ahead"] == 0, "上传后没有改动、没有未推送的提交")
    cloudKeys = _json.loads(unseal(_json.loads((service.library.path / "keys/keys.json").read_text(encoding="utf-8")),
                                   "cloud-pass-123"))["entries"]
    check(len(cloudKeys) == len(service.keys.load()), "密钥加密写进云端库")

    # 拉下来合并：本机改动不会被盖掉，而是收进库
    write_skill(claudeSkills, "local-only", "edited again")
    claudeRules = home / ".claude/CLAUDE.md"
    claudeRules.write_text(claudeRules.read_text(encoding="utf-8") + "new line\n", encoding="utf-8")
    service.sync_pull()
    check("edited again" in (master / "SKILL.md").read_text(encoding="utf-8")
          and (claudeSkills / "local-only" / "_work" / "run.png").is_file(), "拉下来合并保留本机改动，_work 保留")
    check("new line" in service.library.rulesPath.read_text(encoding="utf-8")
          and "new line" in (home / ".codex/AGENTS.md").read_text(encoding="utf-8"), "改过的规则收进正本，再写给所有 AI")

    # 密钥合并：云端多出来的加进本机，一边失效算失效
    first = service.keys.load()[0]
    incoming = [{**first, "keys": [{**first["keys"][0], "status": "failed", "reason": "x"}]},
                {"id": "zz", "name": "from-other-pc", "note": "", "env": "OTHER", "keys": [
                    {"id": "k1", "value": "v" * 20, "label": "", "status": "ok", "failedAt": "", "reason": "",
                     "addedAt": "", "lastUsedAt": ""}]}]
    check(service.keys.merge_sync(incoming) == 2, "合并了云端的新条目和失效标记")
    merged = {entry["name"]: entry for entry in service.keys.load()}
    check("from-other-pc" in merged and merged[first["name"]]["keys"][0]["status"] == "failed", "合并结果正确")

    manifest = service.library.load()
    manifest["mcps"]["elsewhere"] = {"name": "elsewhere", "enabled": True, "secretEnv": [],
                                     "spec": {"type": "stdio", "command": "C:\\no-such-dir\\tool.exe", "args": [], "env": {}}}
    service.library.save(manifest)
    service.sync_all()
    item = mcp_row(service, "elsewhere")
    check(item["absent"] and not item["missing"] and not item["copies"], "别的电脑上的程序本机没有：不装、不算缺")


def test_netproxy() -> None:
    """联网的 git 命令走系统代理；本地命令、用户自己配了代理、代理没开时都不插手。"""
    import netproxy
    saved = netproxy._system_proxy
    try:
        netproxy._system_proxy = lambda: "127.0.0.1:1"
        check("HTTPS_PROXY" not in netproxy.git_env(("fetch",), {}), "代理端口没在监听时直连")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            address = f"127.0.0.1:{listener.getsockname()[1]}"
            netproxy._system_proxy = lambda: address
            check(netproxy.git_env(("push", "-u", "origin"), {}).get("HTTPS_PROXY") == f"http://{address}", "推送走系统代理")
            check("HTTPS_PROXY" not in netproxy.git_env(("status",), {}), "本地命令不读代理")
            check(netproxy.network_env({"HTTPS_PROXY": "http://mine:1"})["HTTPS_PROXY"] == "http://mine:1", "不覆盖用户自己的代理")
    finally:
        netproxy._system_proxy = saved


def test_runtime_skip() -> None:
    """skill 里本机装的运行环境不跟着复制，目标里已有的也不删。"""
    import tempfile
    from skillfs import copy_skill, dir_hash
    with tempfile.TemporaryDirectory(dir=Path.home() / "Downloads") as tmp:
        source, target = Path(tmp) / "src", Path(tmp) / "dst"
        (source / ".runtime" / "Lib").mkdir(parents=True)
        (source / ".runtime" / "Lib" / "big.py").write_text("x")
        (source / "SKILL.md").write_text("new")
        (target / ".runtime").mkdir(parents=True)
        (target / ".runtime" / "keep.txt").write_text("mine")
        (target / "old.md").write_text("old")
        copy_skill(source, target)
        check((target / "SKILL.md").read_text() == "new" and not (target / "old.md").exists(), "复制后内容和源一致")
        check((target / ".runtime" / "keep.txt").exists() and not (target / ".runtime" / "Lib").exists(), "运行环境不复制也不删")
        check(dir_hash(source) == dir_hash(target), "运行环境不影响指纹")


def test_diverge() -> None:
    """两台电脑共用一个云端：各自改了再推，后推的那台自动合并，两边的改动都在。"""
    from library import Library, merge3, Missing
    check(merge3({"a": 1, "b": 1}, {"a": 2, "b": 1}, {"a": 1, "b": 3, "c": 4}) == {"a": 2, "b": 3, "c": 4}, "清单三方合并")
    check(merge3({"a": 1, "b": 1}, {"b": 1}, {"a": 1, "b": 1}) == {"b": 1}, "本机删掉的条目合并后仍删掉")
    check(merge3(Missing, [{"id": "g1"}], [{"id": "g2"}]) == [{"id": "g1"}, {"id": "g2"}], "分组按 id 合并")
    remote = WorkDir / "diverge.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
    home, work = Library(WorkDir / "pc-home"), Library(WorkDir / "pc-work")
    for lib in (home, work):
        lib.ensure()
        lib.set_remote(str(remote))
    write_skill(home.skillsDir, "shared", "v1")
    home.save({"skills": {"shared": {"enabled": True}}, "groups": [{"id": "g1", "name": "甲"}]})
    home.commit("初始")
    home.push()
    work.pull()
    # 家里：加 skill-a，改 shared；公司：加 skill-b，删分组、加别的分组
    write_skill(home.skillsDir, "skill-a")
    write_skill(home.skillsDir, "shared", "home")
    manifest = home.load()
    manifest["skills"]["skill-a"] = {"enabled": True}
    home.save(manifest)
    home.commit("家里改动")
    home.push()
    write_skill(work.skillsDir, "skill-b")
    write_skill(work.skillsDir, "shared", "work")
    manifest = work.load()
    manifest["skills"]["skill-b"] = {"enabled": True}
    manifest["groups"] = [{"id": "g2", "name": "乙"}]
    work.save(manifest)
    work.commit("公司改动")
    work.push()
    merged = work.load()
    check(set(merged["skills"]) == {"shared", "skill-a", "skill-b"} and merged["groups"] == [{"id": "g2", "name": "乙"}],
          "分叉后推送：自动合并清单，两边新加的 skill 都在")
    check("work" in (work.skillsDir / "shared" / "SKILL.md").read_text(encoding="utf-8") and work.status()["ahead"] == 0,
          "同一文件冲突以本机为准，合并结果已推上云端")
    check("合并" in home.pull() or home.load() == merged, "另一台拉取后和云端一致")
    check(home.load() == merged and (home.skillsDir / "skill-b").is_dir(), "另一台拿到对方新加的 skill")


def test_updater() -> None:
    """软件更新：发现落后、只快进拉取、有本机改动时拒绝。"""
    from updater import Updater, UpdateError
    upstream, dev, install = WorkDir / "app-upstream.git", WorkDir / "app-dev", WorkDir / "app-install"
    git = lambda *args, cwd=None: subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)  # noqa: E731
    git("init", "--bare", "-b", "main", str(upstream))
    git("clone", str(upstream), str(dev))
    for repo in (dev,):
        git("config", "user.email", "t@t", cwd=repo)
        git("config", "user.name", "t", cwd=repo)
    (dev / "a.txt").write_text("1", encoding="utf-8")
    git("add", ".", cwd=dev)
    git("commit", "-m", "第一版", cwd=dev)
    git("push", "origin", "main", cwd=dev)
    git("clone", str(upstream), str(install))
    updater = Updater(install)
    check(updater.check()["behind"] == 0, "已是最新")
    (dev / "a.txt").write_text("2", encoding="utf-8")
    git("commit", "-am", "第二版", cwd=dev)
    git("push", "origin", "main", cwd=dev)
    check(updater.check()["behind"] == 1, "发现新版本")
    (install / "a.txt").write_text("本机改动", encoding="utf-8")
    try:
        updater.pull()
        check(False, "本机有改动时不更新")
    except UpdateError:
        check(True, "本机有改动时不更新")
    git("checkout", "--", "a.txt", cwd=install)
    log = updater.pull()
    check("第二版" in log and (install / "a.txt").read_text(encoding="utf-8") == "2" and updater.status["behind"] == 0,
          "更新到新版本")
    check(updater.pull() == "", "没有新版本时什么也不做")
    try:
        Updater(WorkDir / "home").check()
        check(False, "不是 git 安装时给出说明")
    except UpdateError as error:
        check("github.com" in str(error), "不是 git 安装时给出说明")


def test_plugins(service) -> None:
    """用本地临时市场测试插件流程。

    :param service: SkillService
    """
    market = WorkDir / "market"
    pluginDir = market / "plugins" / "demo-img"
    (market / ".claude-plugin").mkdir(parents=True)
    (pluginDir / ".claude-plugin").mkdir(parents=True)
    (market / ".claude-plugin/marketplace.json").write_text(json.dumps(
        {"name": "test-market", "owner": {"name": "t"},
         "plugins": [{"name": "demo-img", "source": "./plugins/demo-img", "description": "测试"}]}), encoding="utf-8")
    (pluginDir / ".claude-plugin/plugin.json").write_text('{"name":"demo-img","version":"0.1.0"}', encoding="utf-8")
    write_skill(pluginDir / "skills", "draw-a")

    service.plugin_add_market(str(market))
    service.plugin_enable("demo-img@test-market")
    item = next(p for p in service.state()["plugins"]["items"] if p["id"] == "demo-img@test-market")
    check(item["installed"] and item["skills"][0]["id"] == "draw-a", "插件安装并展开出里面的 skill")
    check("needConfirm" in service.plugin_disable("demo-img@test-market"), "未上传插件关闭前询问")
    service.plugin_upload("demo-img@test-market")
    service.plugin_disable("demo-img@test-market")
    item = next(p for p in service.state()["plugins"]["items"] if p["id"] == "demo-img@test-market")
    check(not item["installed"] and item["inCloud"], "插件关闭=卸载，云端记录保留")

    # 模拟新电脑：清单里是启用，但本机没装，也没添加市场
    manifest = service.library.load()
    manifest["plugins"]["demo-img@test-market"]["enabled"] = True
    service.library.save(manifest)
    subprocess.run(["claude", "plugin", "marketplace", "remove", "test-market"], capture_output=True, shell=True)
    service.sync_all()
    item = next(p for p in service.state()["plugins"]["items"] if p["id"] == "demo-img@test-market")
    check(item["installed"], "一键同步按清单把插件装回")
    service.plugin_delete("demo-img@test-market", True)
    check(not service.state()["plugins"]["items"], "插件彻底删除")


if __name__ == "__main__":
    main()
