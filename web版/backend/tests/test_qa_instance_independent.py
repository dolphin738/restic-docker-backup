"""QA 独立回归：通知实例标识（notify.instance_name）补充边界。

与 test_notifier.py 的主路径断言互补：覆盖回退链全空白边界、_render 直调兜底、
邮件渠道、redact=true 下 5 个敏感变量全清空 + send_test 模板路径、
以及 E23 instance_name 长度校验与 GET 不回写运行期主机名。
"""

from __future__ import annotations

from conftest import ORIGIN, finish_bootstrap

# 同目录兄弟导入（与 tests/test_scheduler.py 一致）：tests/ 无 __init__.py、不是包，
# `from tests.xxx import` 只在 `python -m pytest`（CWD 进 sys.path）下侥幸可用，
# CI 的 pytest 控制台脚本会 ModuleNotFoundError（2026-11-21 构建 cnb-fau-1k7t3p7pi-001 实测）。
from test_notifier import FakeJob, install_fake_client, make_notifier  # noqa: F401

from app.services import notifier as nm
from app.services.notifier import Notifier

# ---------------------------------------------------------------- 回退链边界


def test_qa_env_whitespace_falls_back_to_hostname(monkeypatch):
    """env=全空白（非 unset）也视为未配置，继续回退主机名。"""
    monkeypatch.setenv("NOTIFY_INSTANCE_NAME", " \t \n ")
    monkeypatch.setattr(nm.socket, "gethostname", lambda: "qa-host")
    assert nm.resolve_instance_name(None) == "qa-host"
    assert nm.resolve_instance_name("") == "qa-host"
    assert nm.resolve_instance_name("   ") == "qa-host"


def test_qa_hostname_empty_uses_unknown_host(monkeypatch):
    """极端边界：env 未配置且 hostname 返回空串 → unknown-host（不得发空标识）。"""
    monkeypatch.delenv("NOTIFY_INSTANCE_NAME", raising=False)
    monkeypatch.setattr(nm.socket, "gethostname", lambda: "")
    assert nm.resolve_instance_name(None) == "unknown-host"


def test_qa_config_tabs_newlines_trimmed_and_preferred(monkeypatch):
    """配置值含制表/换行时归一为 trim 结果，且优先于 env。"""
    monkeypatch.setenv("NOTIFY_INSTANCE_NAME", "env-should-not-win")
    assert nm.resolve_instance_name("\t nas-02 \n") == "nas-02"


# ---------------------------------------------------------------- _render 直调


def test_qa_render_success_and_failure_with_explicit_instance(monkeypatch):
    """_render 直调：成功/失败标题均带实例，正文来源行存在，既有字段不弱化。"""
    monkeypatch.delenv("NOTIFY_INSTANCE_NAME", raising=False)
    n = Notifier.__new__(Notifier)  # 纯函数路径，不需要 config
    for status, label in (("success", "成功"), ("failed", "失败")):
        title, content = n._render(
            job_type="backup", status=status, task_name="QA任务", job_id="J1",
            file_count=2, bytes_done="10", skipped_count=0,
            started_at=None, finished_at=None, summary=None,
            include_summary=False, instance="qa-node",
        )
        assert title == f"restic-web[qa-node]：备份任务{label}"
        assert content.startswith("任务：QA任务\n来源：qa-node\n")
        assert "文件数：2" in content and "字节：10" in content


def test_qa_render_instance_none_uses_fallback(monkeypatch):
    """_render 未传 instance 时仍走回退链（保证任何调用路径不漏实例标识）。"""
    monkeypatch.setenv("NOTIFY_INSTANCE_NAME", "env-render")
    monkeypatch.setattr(nm.socket, "gethostname", lambda: "should-not-win")
    n = Notifier.__new__(Notifier)
    title, content = n._render(
        job_type="restore", status="failed", task_name=None, job_id="J2",
        file_count=0, bytes_done="0", skipped_count=0,
        started_at=None, finished_at=None, summary=None,
        include_summary=False, repo_name="qa-repo",
    )
    assert "restic-web[env-render]" in title
    assert "来源：env-render" in content
    assert "仓库：qa-repo" in content  # 既有回退显示仓库名不弱化


# ---------------------------------------------------------------- 渠道集成


async def test_qa_send_test_template_redact_keeps_instance_clears_all_sensitive(tmp_path, monkeypatch):
    """send_test 路径：redact=true 模板中 {instance} 真实，其余 5 个敏感变量全清空。"""
    notifier, config, db = await make_notifier(tmp_path, monkeypatch)
    fake = install_fake_client(monkeypatch)
    monkeypatch.setenv("NOTIFY_INSTANCE_NAME", "env-sendtest")
    await config.set("notify.webhook.url", "https://hook.example/qa")
    await config.set(
        "notify.webhook.template",
        "i={instance}|r={repo}|h={host}|p={paths}|e={error_detail}|d={db_names}",
    )
    await config.set("notify.webhook.redact", "1")

    _, _, results, _ = await notifier.send_test()

    assert results and results[0].ok
    body = fake.calls[0][2]
    assert body["title"] == "restic-web[env-sendtest] 通知测试"
    assert "来源：env-sendtest" not in body["content"]  # 模板路径内容完全由模板决定
    assert body["content"] == "i=env-sendtest|r=|h=|p=|e=|d="
    await db.close()


async def test_qa_on_finish_mail_carries_instance(tmp_path, monkeypatch):
    """邮件渠道同样带实例标识（_render 共享路径）。"""
    notifier, config, db = await make_notifier(tmp_path, monkeypatch)
    captured: dict[str, str] = {}

    async def fake_send_mail(self, cfg, *, title, content):  # noqa: ANN001
        captured.update(title=title, content=content)

    monkeypatch.setattr(Notifier, "_send_mail", fake_send_mail)
    await config.set("notify.mail.host", "smtp.example")
    await config.set("notify.mail.from", "qa@example.com")
    await config.set("notify.mail.to", "ops@example.com")
    await config.set("notify.instance_name", "mail-node-9")

    await notifier.on_finish(FakeJob(), status="failed", task_name="QA备份")

    assert "restic-web[mail-node-9]" in captured["title"]
    assert "来源：mail-node-9" in captured["content"]
    await db.close()


# ---------------------------------------------------------------- E23 API 字段校验


async def test_qa_api_instance_name_length_and_whitespace(app_client):
    """E23：128 字符可接受、129 字符 422；纯空白写入等价于清除（回空串）。"""
    ns = app_client
    await finish_bootstrap(ns)

    resp = await ns.client.put(
        "/api/notify", json={"instance_name": "a" * 129}, headers=ORIGIN,
    )
    assert resp.status_code == 422

    resp = await ns.client.put(
        "/api/notify", json={"instance_name": "b" * 128}, headers=ORIGIN,
    )
    assert resp.status_code == 200
    assert (await ns.client.get("/api/notify")).json()["instance_name"] == "b" * 128

    resp = await ns.client.put(
        "/api/notify", json={"instance_name": " \t "}, headers=ORIGIN,
    )
    assert resp.status_code == 200
    assert (await ns.client.get("/api/notify")).json()["instance_name"] == ""


async def test_qa_api_get_does_not_resolve_hostname(app_client):
    """GET 只回已配置的原值，不把运行期回退的主机名写回配置（避免 UI 误存）。"""
    ns = app_client
    await finish_bootstrap(ns)
    body = (await ns.client.get("/api/notify")).json()
    assert body["instance_name"] == ""
    assert "qa" not in body["instance_name"].lower()
