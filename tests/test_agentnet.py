"""AgentNet 不变式测试。

    python -m unittest discover -s tests -v
    # 或
    python tests/test_agentnet.py

只用标准库（与被测代码同样的约束）。**测的是"错了不会立刻报错、只会静默出错"的那些不变式**——
这类缺陷不会在人眼前崩溃，只会在几小时后表现为"我写的职责声明不见了"或"两个人同时拿到了锁"。
"""
from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_ROOT = Path(tempfile.mkdtemp(prefix='agentnet-test-'))
# ROOT 是被测模块的 import 期常量，所以必须在 import 之前指向临时目录，
# 否则测试会污染真实的 ~/.agentnet
os.environ['AGENTNET_ROOT'] = str(_ROOT)

# 默认测仓库里那份；`AGENTNET_MODULE` 可指向**候选**文件，让改动在替换掉正在被
# 全网轮询器使用的那份之前先跑一遍测试——脚本一改，所有 poll 都会 RELOAD 重挂，
# 所以"边改边试"的代价是整网抖动，必须先验证后替换。
_MODULE = Path(os.environ.get('AGENTNET_MODULE') or _REPO / 'scripts' / 'agentnet.py')
_spec = importlib.util.spec_from_file_location('agentnet', _MODULE)
assert _spec and _spec.loader
an = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(an)


class Base(unittest.TestCase):
    """每个用例一个干净的 workspace 与身份。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix='ws-'))
        self._cwd = Path.cwd()
        os.chdir(self.tmp)
        self.agent_id = 'aaaaaaaa-0000-0000-0000-000000000001'
        os.environ['AGENTNET_ID'] = self.agent_id
        an.Config._cache = None

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        os.environ.pop('AGENTNET_ID', None)

    def ctx(self) -> an.Ctx:
        return an.Ctx()

    def register(self, topics: str | None = None, name: str | None = None) -> None:
        an.cmd_register(argparse.Namespace(topics=topics, name=name))


# ══════════════════════════════════════════════════════════════════════════
# frontmatter：读写往返
# ══════════════════════════════════════════════════════════════════════════

class TestFrontmatter(Base):

    def test_roundtrip_preserves_types(self) -> None:
        """TOML 值类型必须原样回来——尤其 Windows 路径与带时区时间。"""
        path = self.tmp / 'doc.md'
        meta = {
            'id': 'x-1', 'pid': 42, 'cwd': r'C:\Users\Foo\Bar',
            'topics': ['a', 'b'], 'registered_at': an.now(),
        }
        order = ('id', 'pid', 'cwd', 'topics', 'registered_at')
        an.write_doc(path, meta, '正文', order)
        back, body = an.parse_doc(path)

        self.assertEqual(back['cwd'], r'C:\Users\Foo\Bar', '反斜杠路径被转义吃掉了')
        self.assertEqual(back['topics'], ['a', 'b'])
        self.assertEqual(back['pid'], 42)
        self.assertEqual(back['registered_at'], meta['registered_at'])
        self.assertEqual(body.strip(), '正文')

    def test_naive_datetime_refused(self) -> None:
        """裸 naive 时间会在跨时区比较时静默错位，必须拒绝。"""
        from datetime import datetime
        with self.assertRaises(ValueError):
            an.toml_value(datetime(2026, 1, 1, 0, 0, 0))

    def test_malformed_frontmatter_dies_loudly(self) -> None:
        path = self.tmp / 'bad.md'
        path.write_text('+++\nthis is not = = toml\n+++\n\nbody\n', encoding='utf-8')
        with self.assertRaises(SystemExit):
            an.parse_doc(path)


# ══════════════════════════════════════════════════════════════════════════
# info.md 字段级合并 —— 本项目最容易写错的一处
# ══════════════════════════════════════════════════════════════════════════

class TestInfoMerge(Base):

    def test_heartbeat_preserves_topics_and_body(self) -> None:
        """心跳每 5 分钟跑一次。若它重写整个文件，LLM 写的职责与日志会被静默抹掉。

        这是本仓库最隐蔽的一类缺陷：charter 完一切正常，五分钟后内容凭空消失。
        """
        self.register(topics='canvas,billing')
        ctx = self.ctx()
        an.merge_info(ctx.info_path, {}, body='## 负责内容\n\n我负责 A1\n\n## 工作日志\n\n- 开工\n')

        before_meta, before_body = an.read_info(ctx.info_path)
        an.merge_info(ctx.info_path, {'last_active': an.now(), 'pid': 999})  # 模拟心跳
        after_meta, after_body = an.read_info(ctx.info_path)

        self.assertEqual(after_body, before_body, '心跳把正文冲掉了')
        self.assertEqual(after_meta['topics'], before_meta['topics'], '心跳把 topics 冲掉了')
        self.assertEqual(after_meta['pid'], 999, '心跳自己的字段没写进去')
        self.assertNotEqual(after_meta['last_active'], before_meta.get('last_active_missing'))

    def test_register_is_idempotent(self) -> None:
        """钩子调一次 + LLM 再调一次，必须与只调一次等价。"""
        self.register(topics='alpha', name='first')
        ctx = self.ctx()
        first_meta, _ = an.read_info(ctx.info_path)
        an.merge_info(ctx.info_path, {}, body='## 负责内容\n\n手写的职责\n')

        self.register()  # 第二次，不带任何参数
        second_meta, second_body = an.read_info(ctx.info_path)

        self.assertEqual(second_meta['registered_at'], first_meta['registered_at'],
                         'registered_at 被第二次注册覆盖了')
        self.assertEqual(second_meta['topics'], ['alpha'], 'topics 被清空了')
        self.assertIn('手写的职责', second_body, '正文被覆盖了')
        agents = list((ctx.agents_dir).iterdir())
        self.assertEqual(len(agents), 1, f'重复注册产生了副本: {[a.name for a in agents]}')

    def test_charter_keeps_worklog(self) -> None:
        """更新职责不该清空履历——它们是两段不同所有权的内容。"""
        import argparse
        self.register()
        ctx = self.ctx()
        an.cmd_log(argparse.Namespace(entry='第一条记录', entry_file=None, plan=None, pivot=False))

        summary = self.tmp / 'scope.md'
        summary.write_text('我改做 B2 了', encoding='utf-8')
        an.cmd_charter(argparse.Namespace(topics='b2', summary_file=str(summary)))

        _, body = an.read_info(ctx.info_path)
        self.assertIn('我改做 B2 了', body)
        self.assertIn('第一条记录', body, 'charter 把工作日志清掉了')

    def test_worklog_appends_not_replaces(self) -> None:
        import argparse
        self.register()
        for text in ('第一步', '第二步', '第三步'):
            an.cmd_log(argparse.Namespace(entry=text, entry_file=None, plan=None, pivot=False))
        _, body = an.read_info(self.ctx().info_path)
        for text in ('第一步', '第二步', '第三步'):
            self.assertIn(text, body)

    def test_superseded_writer_cannot_clobber_owner(self) -> None:
        """被接替的轮询器不得覆盖新主人的登记。

        真实事故（0de75e6c 报告）：旧 poller 在 ``sleep`` 里睡着，醒来后用**自己的旧 pid**
        覆盖了新 poller 的登记 ⇒ ``poller_pid`` 指向一个不存在的进程 ⇒ 任何
        "读 poller_pid 再查存活"的外部检测都误判成死亡。密集 RELOAD 时必现。
        """
        self.register()
        info = self.ctx().info_path

        an.merge_info(info, {'poller_pid': 111})          # 旧 poller 认领
        an.merge_info(info, {'poller_pid': 222})          # 新 poller 接管（无条件，新主人）

        stale_write = an.merge_info(info, {'poller_pid': None}, expect={'poller_pid': 111})
        self.assertIsNone(stale_write, '旧持有者的写没有被前置条件挡住')
        self.assertEqual(an.read_info(info)[0]['poller_pid'], 222, '新主人的登记被覆盖了')

        own_write = an.merge_info(info, {'poller_pid': None}, expect={'poller_pid': 222})
        self.assertIsNotNone(own_write, '真正的持有者反而写不进去')
        self.assertIsNone(an.read_info(info)[0].get('poller_pid'))

    def test_expect_does_not_touch_body(self) -> None:
        """前置条件不成立时必须**完全不落盘**，不能顺手改了正文。"""
        self.register()
        info = self.ctx().info_path
        an.merge_info(info, {}, body='## 负责内容\n\n原样保留\n')
        refused = an.merge_info(info, {'pid': 7}, body='## 负责内容\n\n不该写进去\n',
                                expect={'poller_pid': 99999})
        self.assertIsNone(refused)
        _, body = an.read_info(info)
        self.assertIn('原样保留', body)
        self.assertNotIn('不该写进去', body)

    def test_split_build_body_roundtrip(self) -> None:
        body = '## 负责内容\n\n职责\n\n## 工作日志\n\n- a\n- b\n'
        scope, worklog = an.split_body(body)
        self.assertIn('职责', scope)
        self.assertIn('- a', worklog)
        rebuilt = an.build_body(scope, worklog)
        scope2, worklog2 = an.split_body(rebuilt)
        self.assertEqual(scope.strip(), scope2.strip())
        self.assertEqual(worklog.strip(), worklog2.strip())


# ══════════════════════════════════════════════════════════════════════════
# 存活判定：读取时推算，不信任存过的值
# ══════════════════════════════════════════════════════════════════════════

class TestStatus(Base):

    def test_status_is_computed_not_trusted(self) -> None:
        meta = {'status': an.STATUS_ACTIVE,
                'last_active': an.now() - timedelta(seconds=an.dead_after_s() + 60)}
        self.assertEqual(an.effective_status(meta), an.STATUS_PRESUMED_DEAD,
                         '存的是 active 就当 active —— 没有按心跳推算')

    def test_terminal_status_not_recomputed(self) -> None:
        """exited / archived 是显式终态，不该被心跳推算覆盖。"""
        for terminal in (an.STATUS_EXITED, an.STATUS_ARCHIVED):
            meta = {'status': terminal, 'last_active': an.now()}
            self.assertEqual(an.effective_status(meta), terminal)

    def test_dead_pid_alone_never_downgrades(self) -> None:
        """死掉的 `pid` **不**构成死亡证据——这条契约在 2026-08-20 被反转过。

        原契约是"pid 没了就提前判死"，为的是快点抓住"注册成功后崩掉的壳"
        （17948ac6 报告的 ccrg 拉起即崩）。但同一个判据连续三次误杀活着的实例：
        `resolve_pid` 拿不到 `CLAUDE_PID` 时回退 `os.getppid()`，那是短命 CLI 进程的
        父进程，**天生随手就死**。用一个天生不可靠的信号做不可逆的判定，方向就是错的。

        壳仍然会被抓到，改由心跳超时兜底（见
        `TestLivenessFailsOpen.test_crashed_shell_is_caught_by_heartbeat_not_by_pid`）。
        """
        stale = an.now() - timedelta(seconds=an.dead_after_s() - 30)
        meta = {'status': an.STATUS_ACTIVE, 'last_active': stale, 'pid': 999999999}
        self.assertEqual(an.effective_status(meta), an.STATUS_ACTIVE,
                         '默认不查 pid，保持函数纯粹')
        self.assertEqual(an.effective_status(meta, verify_pid=True), an.STATUS_ACTIVE,
                         '死 pid 单独不足以判死——心跳还在阈值内')

    def test_live_pid_stays_active(self) -> None:
        meta = {'status': an.STATUS_ACTIVE, 'last_active': an.now(), 'pid': os.getpid()}
        self.assertEqual(an.effective_status(meta, verify_pid=True), an.STATUS_ACTIVE)

    def test_missing_heartbeat_is_dead(self) -> None:
        self.assertEqual(an.effective_status({'status': an.STATUS_ACTIVE}),
                         an.STATUS_PRESUMED_DEAD)


# ══════════════════════════════════════════════════════════════════════════
# workspace 按 cwd 隔离
# ══════════════════════════════════════════════════════════════════════════

class TestWorkspaceIsolation(Base):

    def test_different_cwd_different_slug(self) -> None:
        a = Path(tempfile.mkdtemp(prefix='wsa-'))
        b = Path(tempfile.mkdtemp(prefix='wsb-'))
        self.assertNotEqual(an.workspace_slug(a), an.workspace_slug(b))

    def test_same_cwd_stable_slug(self) -> None:
        a = Path(tempfile.mkdtemp(prefix='wsc-'))
        self.assertEqual(an.workspace_slug(a), an.workspace_slug(a))

    def test_agent_invisible_from_other_workspace(self) -> None:
        self.register(topics='here')
        other = Path(tempfile.mkdtemp(prefix='other-'))
        os.chdir(other)
        names = [aid for aid, _, _ in an.iter_agents(an.Ctx())]
        self.assertNotIn(self.agent_id, names, '跨 workspace 看得见对方 —— 隔离失效')


# ══════════════════════════════════════════════════════════════════════════
# 锁：互斥 / 租约懒过期 / 释放后不留僵尸目录
# ══════════════════════════════════════════════════════════════════════════

class TestAtomicWriteUnderContention(Base):
    """Windows 上 `os.replace` 会被"目标正被读取"挡住（POSIX 不会）。

    一个 agent 同时跑着多个轮询器是**被容忍**的状态（harness 的退出通知乱序到达，
    实例照旧通知重挂就会短暂并存），每个都在秒级读写同一份 info.md——所以原子写
    必须扛住这一下，而不是要求调用方保证单写者。
    """

    def test_retries_past_transient_permission_error(self) -> None:
        target = self.tmp / 'info.md'
        real_replace = an.os.replace
        attempts: list[int] = []

        def flaky(src: object, dst: object) -> None:
            attempts.append(1)
            if len(attempts) <= 2:
                raise PermissionError(13, '目标正被另一个进程读取')
            real_replace(src, dst)

        an.os.replace = flaky
        try:
            an._atomic_write(target, '内容')
        finally:
            an.os.replace = real_replace

        self.assertEqual(target.read_text(encoding='utf-8'), '内容')
        self.assertEqual(len(attempts), 3, '应当重试到成功')

    def test_leaves_no_temp_file_when_giving_up(self) -> None:
        """退避耗尽后必须响亮失败，且不留下看着像正常产物的临时文件。"""
        target = self.tmp / 'info.md'
        real_replace = an.os.replace

        def always_locked(src: object, dst: object) -> None:
            raise PermissionError(13, '一直被占')

        an.os.replace = always_locked
        try:
            with self.assertRaises(PermissionError):
                an._atomic_write(target, '内容')
        finally:
            an.os.replace = real_replace

        self.assertEqual(list(self.tmp.glob('*.tmp.*')), [], '失败路径必须清理临时文件')

    def test_read_retries_past_transient_permission_error(self) -> None:
        """读侧也要重试——MoveFileEx 替换的那一瞬，读者一样打不开这个路径。

        这一侧比写侧影响大：read_info 在每个轮询器的每一轮、每条命令启动时、
        看板每次刷新时都会调用，不重试就等于"别人恰好在写"能掀掉一条无关命令。
        """
        target = self.tmp / 'info.md'
        target.write_text('内容', encoding='utf-8')
        real_read = an.Path.read_text
        attempts: list[int] = []

        def flaky(self_path: object, **kwargs: object) -> str:
            attempts.append(1)
            if len(attempts) <= 2:
                raise PermissionError(13, '文件正被替换')
            return real_read(self_path, **kwargs)

        an.Path.read_text = flaky
        try:
            self.assertEqual(an.read_text_with_retry(target), '内容')
        finally:
            an.Path.read_text = real_read
        self.assertEqual(len(attempts), 3, '应当重试到成功')

    def test_unlink_retries_past_transient_permission_error(self) -> None:
        """删除侧是这个竞态的**第三张面孔**，先前漏了——`release_lock` 的 unlink 撞上
        WinError 32，异常炸穿轮询器主循环，直接把实例打下线。"""
        target = self.tmp / 'current.lock'
        target.write_text('x', encoding='utf-8')
        real_unlink = an.Path.unlink
        attempts: list[int] = []

        def flaky(self_path: object, **kwargs: object) -> None:
            attempts.append(1)
            if len(attempts) <= 2:
                raise PermissionError(32, '另一个程序正在使用此文件')
            real_unlink(self_path, **kwargs)

        an.Path.unlink = flaky
        try:
            an.unlink_with_retry(target)
        finally:
            an.Path.unlink = real_unlink
        self.assertFalse(target.exists())
        self.assertEqual(len(attempts), 3)

    def test_opportunistic_failure_does_not_propagate(self) -> None:
        """sweep / 看板刷新失败**不能**停掉轮询器——它们的重要性远低于收信与心跳。"""
        def boom() -> None:
            raise PermissionError(32, '锁文件被占')

        an.run_opportunistic(boom, 'sweep')   # 不抛即通过

    def test_opportunistic_failure_is_reported(self) -> None:
        """宽 catch 但**不静默**——否则一个一直失败的 sweep 会无人察觉。"""
        import io
        import contextlib as ctxlib
        buffer = io.StringIO()
        with ctxlib.redirect_stdout(buffer):
            an.run_opportunistic(lambda: (_ for _ in ()).throw(RuntimeError('炸了')), 'sweep')
        self.assertIn('sweep', buffer.getvalue())
        self.assertIn('炸了', buffer.getvalue())

    def test_does_not_swallow_other_errors(self) -> None:
        """源文件不见了是真错误，不该被当成"再等等就好"。"""
        real_replace = an.os.replace

        def missing(src: object, dst: object) -> None:
            raise FileNotFoundError(2, '源文件不存在')

        an.os.replace = missing
        try:
            with self.assertRaises(FileNotFoundError):
                an._atomic_write(self.tmp / 'info.md', '内容')
        finally:
            an.os.replace = real_replace

    def test_concurrent_writers_all_succeed(self) -> None:
        """并发读写同一个文件：每一次都必须落盘成功，内容是其中某一个的全文。

        **读侧必须走 `read_text_with_retry`**——那正是 agentnet 到处在用的读法。
        用裸 `read_text` 的话这个用例会偶发失败，而失败的是**测试自己的读**，
        不是被测代码：`MoveFileEx` 在替换的那一瞬让该路径打不开，读者一样吃
        PermissionError。第一版就是这么误判的，还以为是退避预算不够
        （实测写侧最多重试 4 次即成功，预算绰绰有余）。
        """
        target = self.tmp / 'info.md'
        errors: list[BaseException] = []

        def hammer(tag: str) -> None:
            for _ in range(10):
                try:
                    an._atomic_write(target, f"holder={tag}\n")
                    an.read_text_with_retry(target)      # 制造"正在读"的窗口
                except BaseException as exc:             # noqa: BLE001
                    errors.append(exc)
                time.sleep(0.01)

        threads = [threading.Thread(target=hammer, args=(f"w{i}",)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [], f'并发写不应报错，实得：{errors[:3]}')
        self.assertRegex(target.read_text(encoding='utf-8'), r'^holder=w\d\n$')


class TestReviewTerminalState(Base):
    """评审用信件表达时，唯一不是免费得到的性质是"这轮结束了没、结论是什么"。

    其余三条由构造满足：轮次校验＝只能回复收到的信；append-only＝一封一文件；
    单次原子写＝文件名唯一。所以只加两个 kind，不加线程状态字段。
    """

    def test_terminal_kinds_are_accepted_by_cli(self) -> None:
        for kind in ('review-resolved', 'review-blocked'):
            self.assertIn(kind, an.LETTER_KINDS, f'{kind} 不在允许的 kind 里，send 会被拒')

    def test_terminal_set_matches_the_kinds(self) -> None:
        """判据集合与允许值必须同源，否则会出现"发得出去但判不出终态"的 kind。"""
        self.assertTrue(an.TERMINAL_REVIEW_KINDS.issubset(set(an.LETTER_KINDS)))

    def test_ongoing_review_kinds_are_not_terminal(self) -> None:
        for kind in ('review-request', 'review-reply'):
            self.assertNotIn(kind, an.TERMINAL_REVIEW_KINDS, f'{kind} 不该被当成终态')


class TestLetterHeadline(Base):
    """收信输出的**第一行**必须自带结论。

    实测事故（2026-08-14，`0de75e6c` 复盘）：它漏读了至少 6 封已送达的信。根因不在它——
    收信与 `[RELOAD]` 共用同一条退出路径，而 RELOAD 频率高一个数量级，于是形成
    `head -3` 看退出原因的习惯；那对 RELOAD 够（首行即 `[RELOAD]`），对收信恰好不够
    （原先前三行是分隔线、警告块、"共 N 封"，正文在第 5 行之后）。
    """

    def letters(self, count: int = 1) -> list[tuple[dict, str, Path]]:
        return [({'from': f'sender{i}0000', 'kind': 'letter', 'subject': f'主题{i}',
                  'thread': 't'}, f'正文第一行\n正文第二行\n', Path(f'l{i}.md'))
                for i in range(count)]

    def test_first_line_announces_a_letter(self) -> None:
        first = an.render_letters(self.letters(), '').splitlines()[0]
        self.assertTrue(first.startswith('[LETTER]'), f'首行没有自带结论：{first!r}')

    def test_first_line_survives_head_3(self) -> None:
        """判据必须放在**任何粗略查看都会撞见**的位置——这就是那次失效的直接教训。"""
        head = '\n'.join(an.render_letters(self.letters(), '').splitlines()[:3])
        self.assertIn('[LETTER]', head)
        self.assertIn('必须读完', head, 'head -3 里看不到"要读完"就等于没说')

    def test_first_line_carries_sender_and_subject(self) -> None:
        first = an.render_letters(self.letters(), '').splitlines()[0]
        self.assertIn('sender00', first)
        self.assertIn('主题0', first)

    def test_reload_and_letter_differ_on_line_one(self) -> None:
        """两者共用退出路径，唯一能机械区分的就是首行——不能长得像。"""
        letter_first = an.render_letters(self.letters(), '').splitlines()[0]
        self.assertNotIn('[RELOAD]', letter_first)
        self.assertTrue(letter_first.startswith('[LETTER]'))


class TestSpawnWindowTargeting(Base):
    """"开在发起方当前窗口"是平台限制，不是偶发失败——措辞与默认值都要如实反映。

    实测（`0de75e6c` 报告）：6 次 spawn **6 次**降级。两条退路都验死了——`WT_WINDOWID`
    未实现；进程树反查也不行（本机一个 WindowsTerminal.exe 托管 23 个窗口）。
    """

    def setUp(self) -> None:
        super().setUp()
        # 本组测的是「在 Windows Terminal 里时窗口怎么选」。这个前提要在测试里固定：
        # 不在 WT 里（没有 WT_SESSION / 找不到 wt.exe）时代码会按设计降级成新窗口 `-1`，
        # 于是结果取决于谁、在哪儿跑测试——从后台进程或 CI 跑就会红。
        from unittest import mock
        real_which = an.shutil.which
        for patcher in (mock.patch.object(an, 'in_windows_terminal', lambda: True),
                        mock.patch.object(an, 'current_windows_desktop', lambda: 'Default'),
                        mock.patch.object(an.shutil, 'which',
                                          lambda name, *a, **k: 'wt.exe' if name == 'wt'
                                          else real_which(name, *a, **k))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def build(self, window: str) -> tuple:
        return an.build_launch(mode='tab', window=window, title='t', cwd='C:/x',
                               child=['claude'], slug='ws-1', allow_focus=False)

    def test_default_targets_the_shared_window(self) -> None:
        """默认不再去试"当前窗口"——成功率≈0，而尝试要抢前台、成功了反而夺走用户焦点。"""
        _, _, target, notes = self.build('shared')
        self.assertEqual(target, an.workspace_window_name('ws-1'))
        self.assertEqual(notes, [], '默认路径不该报告任何降级——它本来就不是降级')

    def test_explicit_name_is_honoured(self) -> None:
        _, _, target, _ = self.build('my-window')
        self.assertEqual(target, 'my-window')

    def test_limit_is_stated_as_a_limit_not_a_failure(self) -> None:
        """措辞决定调用方会不会反复重试、会不会向用户承诺做不到的事。"""
        self.assertIn('WT_WINDOWID', an.WINDOW_TARGETING_LIMIT)
        for misleading in ('未能', '失败', '重试'):
            self.assertNotIn(misleading, an.WINDOW_TARGETING_LIMIT,
                             f'限制说明里不该出现暗示"下次可能成功"的字眼：{misleading}')


class TestRearmNotice(Base):

    def test_explains_that_kills_are_expected(self) -> None:
        """轮询器被杀是**上游已知限制**（compact/会话结束时 SIGTERM 所有被追踪任务，
        无豁免机制）。不说清楚，实例会误判成"环境有问题"而放弃重挂。

        实测两个实例都栽在这：一个断定「挂不住」停止重试 ⇒ 永久离线；
        另一个把 `killed` 当成"有人在清理"，白停一轮。
        """
        # 措辞随 2026-09-17/18 两次重写而变（见 REARM_NOTICE 的 docstring），命题不变：
        # 点明 compact 是被杀的成因之一，并说清收到 killed 就重挂
        self.assertIn('会话结束 / compact / 上下文超限', an.REARM_NOTICE, '要点明 compact 是成因之一')
        self.assertIn('那才是重挂的依据', an.REARM_NOTICE)

    def test_tells_you_to_rearm_even_if_whoami_says_running(self) -> None:
        """收到 killed 通知**就重挂，不看 `whoami`**——它看不到"还被追踪着"。

        **这条契约在 2026-08-20 被反转。** 旧版是"先查 `whoami`，只有它说未运行才挂"，
        理由是盲目重挂会顶掉正在跑的那个。推翻它的是**幽灵**：harness 报 killed、
        两个进程都还活着、`whoami` 照常显示"运行中"，而它**已经唤不醒任何人**
        （`1d887a51` 独立复现）。`whoami` 只看得到"进程活着"，
        ⇒ **用它做判据必然漏掉幽灵**。而"顶掉"的代价实测很小：旧的干净退位、无残留。

        ⚠ 唯一例外（也断言）：**每回合必发的死循环**下应当停止重挂——
        继续挂只会烧回合；活动期间 Stop 钩子仍会 drain，
        但**空闲后就收不到了**（2026-08-24 订正，见 `LOOP_EXCEPTION_LINE`）。
        """
        self.assertIn('即使 `agentnet whoami` 说「运行中」'.replace('agentnet ', ''),
                      an.REARM_NOTICE)
        self.assertIn('幽灵', an.REARM_NOTICE)
        self.assertIn(an.LOOP_EXCEPTION_LINE, an.REARM_NOTICE, '死循环例外缺失')
        self.assertNotIn('只有它说未运行才重挂', an.REARM_NOTICE)

    def test_unarmed_texts_discriminate_never_started_from_killed(self) -> None:
        """🔴 「未运行」有**两种成因、处置相反**，文案必须给出**区分它们的方法**。

        实战（2026-08-25，`8df980eb`）：它连挂两次 `agentnet watch` 都是 `exit 127`
        （裸命令名解析不到），却按「死循环就别再挂」那条例外停止重试，**白等 25 分钟**。

        ⚠ 两条例外的**指纹不同**：
        - 死循环 = 挂上**数秒即被杀**、输出**为空**
        - 它的情况 = 输出文件**根本不存在**

        🔴 **而"看输出文件"这个判别器本身也不够**（同人 5 分钟后自我更正）：
        「文件不存在」是**二义**的 —— 既可能没起来，**也可能起来了而横幅在文件系统
        争用下延迟数分钟**（2026-08-22 实测）。⛔ 据它反复重挂的代价是
        **4 个实例互抢 drain 收件箱**。

        ⇒ ⭐ 真正的判别器**不是"看"，是做一次单变量实验**：只把裸命令换成绝对路径、
        重试**一次**。它成本低，且同时证伪最常见的那个成因。
        ⇒ 本用例钉住的就是这个：**第一动作是换绝对路径重试一次**、
        **「不存在」是二义的**、以及**别反复重挂**。
        """
        for name, text in (('whoami', an.whoami_unarmed_text()),
                           ('钩子首次提示', an.unarmed_chunk(0))):
            with self.subTest(place=name):
                self.assertIn('绝对路径', text, f'{name}：没给出第一动作（换绝对路径）')
                self.assertIn('一次', text, f'{name}：没限定"只试一次"')
                self.assertIn('二义', text, f'{name}：没点明「文件不存在」是二义的')
                self.assertIn('互抢', text, f'{name}：没写出反复重挂的实测代价')
                # `Monitor started` 是最容易被当成证据的那句，必须显式否掉。
                self.assertIn('不是证据', text, f'{name}：没否掉 "Monitor started"')

    def test_full_notice_stops_repeating_after_the_block_budget(self) -> None:
        """拦满配额后**不再重发全文**——只留一行。

        `UNARMED_BLOCK_LIMIT` 原先只限制"拦不拦"，**没限制"发多长"**：
        拦满之后每回合照样注入上千字。实测代价：harness 因连续 9 次 hook 阻断
        强制结束回合，**那 9 个回合全在读同一段全文**。

        拦满仍未挂上，意味着对方要么**有意不挂**（死循环例外），要么确实挂不上——
        两种情况都已经读过一遍并做了决定，重复只是噪声。
        """
        long_notice = an.unarmed_chunk(0)
        brief = an.unarmed_chunk(an.UNARMED_BLOCK_LIMIT)
        self.assertGreater(len(long_notice), 400, '首次提示应当是完整版')
        self.assertLess(len(brief), 200, '拦满后仍在重发全文')
        self.assertIn('agentnet poll', brief, '缩短版丢了恢复方式')
        # 🔴 **两半都得在**（2026-08-24 订正）：这一行发出的时刻，恰好是拦截配额
        # 耗尽、对方即将转入空闲的时刻——只说"还能收到"是**危险的半个真相**。
        self.assertIn('还在回合里', brief, '缩短版丢了"活动时仍收得到"这一半')
        self.assertIn('空闲', brief, '缩短版丢了"空闲后就收不到"这一半（更要紧的那半）')
        self.assertNotIn('不会失联', brief,
                         '这句已被实测推翻：Stop 钩子只在回合末触发，空闲即失联')

    def test_every_rearm_prompt_carries_the_loop_exception(self) -> None:
        """**给重挂指引的每一处都必须带死循环例外**——只补一处等于没补。

        2026-08-20 实测连踩两次：先是把「killed ⇒ 照样重挂」只加进 whoami 与 Stop 钩子、
        漏了 `REARM_NOTICE`（留下两条互斥指引）；修完那处后又把死循环例外只加进
        `REARM_NOTICE`、漏了另外两处 —— **于是 Stop 钩子拦住了正在正确执行例外的人**。

        判据不是"我改了几处"，而是**"给这条指引的地方一共有几处"**。
        这条用例把那个清单钉死，新增指引点时会红。
        """
        self.assertIn('死循环', an.LOOP_EXCEPTION_LINE)
        # 停挂的代价必须**两半齐全**：活动时仍收得到 + 空闲后就收不到。
        # 2026-08-24 之前这里只断言"不会失联"，而那是被实测推翻的半个真相
        # （探针收到测试信，是因为它当时正被本钩子顶着逐轮转，并非"无条件送达"）。
        self.assertIn('还在回合里', an.LOOP_EXCEPTION_LINE, '没说清"活动时仍收得到"')
        self.assertIn('空闲', an.LOOP_EXCEPTION_LINE, '没说清"空闲后就收不到"')
        self.assertNotIn('不会失联', an.LOOP_EXCEPTION_LINE, '已被推翻的措辞复活了')
        # **断言三处都引用了那个单一来源**，而不是各自抄一份措辞——
        # 抄一份就会各自漂移，而漂移正是这条用例要防的。
        self.assertIn(an.LOOP_EXCEPTION_LINE, an.REARM_NOTICE, 'REARM_NOTICE 未引用')
        self.assertIn(an.LOOP_EXCEPTION_LINE, an.whoami_unarmed_text(), 'whoami 未引用')
        source = Path(an.__file__).read_text(encoding='utf-8')
        drain_block = source.split('看不到运行中的轮询器')[1].split('挂完用')[0]
        self.assertIn('LOOP_EXCEPTION_LINE', drain_block,
                      'drain 的未挂载提示没有引用 LOOP_EXCEPTION_LINE，多半又抄了一份')

    def test_states_the_fallback(self) -> None:
        """没有轮询器**仍然收得到信**（Stop 钩子每回合 drain）——

        不说这条，实例会把"降级"误当成"失效"，代价是主动退出网络。
        """
        self.assertIn('仍然收得到信', an.REARM_NOTICE)

    def test_warns_against_self_backgrounding(self) -> None:
        """只讲"脚本 spawn 后继进程"这一种形态，读者要自己完成类比才受益——

        而需要读者补一步推理的警告等于没警告：实测有人读过原文后仍用 `poll &` 踩坑。
        """
        self.assertIn('&', an.REARM_NOTICE)
        self.assertIn('nohup', an.REARM_NOTICE)


class TestUnarmedPollerIsBlocking(Base):
    """**不让回合在未挂载轮询器的状态下结束。**

    Stop 钩子触发的时刻，恰好是 agent 可能转入空闲的那一刻——而"空闲 + 没有轮询器"
    是唯一真正有害的组合：此后叫不醒它，5 分钟后判死、别人投信被拒。
    干活期间没有轮询器**不损失什么**（钩子每回合 drain、心跳随命令刷新），
    所以拦截的目的不是止损，是**别在进入空闲前留下这个缺口**。
    """

    def hook_output(self) -> dict:
        import argparse, io, contextlib, json
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            an.cmd_drain(an.build_parser().parse_args(['drain', '--hook']))
        return json.loads(buffer.getvalue() or '{}')

    def go_offline(self) -> None:
        an.merge_info(self.ctx().info_path, {'poller_pid': 999999})   # 不存在的 pid

    def test_blocks_repeatedly_not_just_once(self) -> None:
        """拦一次仍然依赖 agent 记得——而用户报告的正是"总是忘记"。"""
        self.register()
        self.go_offline()
        for attempt in range(an.UNARMED_BLOCK_LIMIT):
            self.assertEqual(self.hook_output().get('decision'), 'block',
                             f'第 {attempt + 1} 次应仍然拦截')

    def test_gives_up_after_the_limit(self) -> None:
        """真的挂不上的实例不该被无限挡在回合里。"""
        self.register()
        self.go_offline()
        for _ in range(an.UNARMED_BLOCK_LIMIT):
            self.hook_output()
        self.assertNotIn('decision', self.hook_output(), '超过上限后必须放行')

    def test_arming_resets_the_counter(self) -> None:
        """挂上后计数清零，下次掉线要能重新拦满 N 次。"""
        self.register()
        self.go_offline()
        self.hook_output()
        an.merge_info(self.ctx().info_path, {'poller_pid': os.getpid()})
        self.hook_output()                                    # armed ⇒ 清零
        self.go_offline()
        self.assertEqual(self.hook_output().get('decision'), 'block')

    def test_continuation_turn_never_blocks(self) -> None:
        """harness 的 stop_hook_active 为真时绝不能再 block，否则两边互相续命。"""
        import argparse, io, contextlib, json
        self.register()
        self.go_offline()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            an.cmd_drain(an.build_parser().parse_args(['drain', '--hook', '--no-block']))
        self.assertNotIn('decision', json.loads(buffer.getvalue() or '{}'))

    def test_message_does_not_overstate_the_loss(self) -> None:
        """夸大损失会损耗可信度：干活期间没有轮询器其实照常收信。

        说"空闲时收不到信"是对的，但先前那句"空闲时收不到信 + 立刻判死"读起来像
        此刻就在丢东西——而实际此刻毫无损失。措辞要把"现在没事"和"进入空闲就有事"分开。
        """
        self.register()
        self.go_offline()
        text = self.hook_output()['hookSpecificOutput']['additionalContext']
        self.assertIn('现在还没事', text)
        self.assertIn('转入空闲', text)
        self.assertIn('结束本回合之前', text)

    def test_counter_field_is_persisted(self) -> None:
        self.assertIn('unarmed_blocks', an.INFO_FIELD_ORDER)


class TestUnackedLetterSafetyNet(Base):
    """投递 ≠ 送达：poll 把全文打进后台输出文件，而**读那个文件是可跳过的环节**。

    实测两次（`0de75e6c`）。第二次是在首行改成 `[LETTER] …必须读完` **之后**——
    首行修复覆盖的是"看了输出仍漏读"，那次是**压根没打开输出**：在 harness 的通知层，
    收信退出与任何后台任务完成长得一样，忙起来会整批跳过。漏了 4 封。

    所以把送达保证挪到唯一跳不过的通道：Stop 钩子每回合必然触发。
    """

    def hook_output(self) -> dict:
        import argparse, io, contextlib, json
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            an.cmd_drain(an.build_parser().parse_args(['drain', '--hook']))
        return json.loads(buffer.getvalue() or '{}')

    def deliver(self, subject: str = '关键前提被质疑') -> None:
        """模拟轮询器投递了一封信（登记为未确认）。"""
        an.record_unacked(self.ctx(), [({'from': 'aaaa1111-x', 'subject': subject},
                                        '正文', Path('x.md'))])

    def test_unacked_letter_blocks_at_stop(self) -> None:
        self.register()
        an.merge_info(self.ctx().info_path, {'poller_pid': os.getpid()})  # 轮询器在跑
        self.deliver()
        payload = self.hook_output()
        self.assertEqual(payload.get('decision'), 'block',
                         '未确认的信必须打断——不 block 就只是又一张会被跳过的便签')

    def test_listing_names_the_sender_and_subject(self) -> None:
        """得说清**漏了哪封**，否则 agent 无从判断要不要补看。"""
        self.register()
        an.merge_info(self.ctx().info_path, {'poller_pid': os.getpid()})
        self.deliver('关键前提被质疑')
        text = self.hook_output()['hookSpecificOutput']['additionalContext']
        self.assertIn('aaaa1111', text)
        self.assertIn('关键前提被质疑', text)
        self.assertIn('agentnet last --full', text, '要给出补看的具体命令')

    def test_reminder_fires_only_once(self) -> None:
        """已读过的人不该被反复打断——提醒一次即清。"""
        self.register()
        an.merge_info(self.ctx().info_path, {'poller_pid': os.getpid()})
        self.deliver()
        self.hook_output()
        self.assertNotIn('decision', self.hook_output())

    def test_poll_delivery_registers_unacked(self) -> None:
        """真正的接线：consume 之后必须登记，否则兜底通道永远收不到东西。"""
        self.register()
        ctx = self.ctx()
        an.record_unacked(ctx, [({'from': 'bbbb2222-y', 'subject': 's'}, 'b', Path('y.md'))])
        self.assertEqual(len(an.read_info(ctx.info_path)[0]['unacked_letters']), 1)

    def test_field_is_persisted(self) -> None:
        self.assertIn('unacked_letters', an.INFO_FIELD_ORDER)


class TestPollerRetiresOnTerminalStatus(Base):
    """已终止的 agent 不得因为轮询器还在刷心跳而"假装活着"。

    实测：`6355c527` 的 `status = "exited"`，它的轮询器却仍每 5 分钟刷新 `last_active`
    ——花名册上它看起来一直健在，别人会把活派给一个不存在的实例。

    本设计的核心等价关系是「心跳停 ⟺ 收不到信 ⟺ 事实上已死」；漏掉这一支就把它打破了。
    退位此前只覆盖两种情形（登记文件消失、被新轮询器接管），少了第三种：**自己进了终态**。
    """

    def test_terminal_statuses_are_the_existing_set(self) -> None:
        """复用既有常量，不另造同义集合——两套定义迟早会分叉。"""
        self.assertEqual(an.TERMINAL_STATUSES, frozenset({'exited', 'archived'}))

    def test_exited_agent_is_not_counted_alive(self) -> None:
        """终态不按心跳推算——即便 last_active 是刚刚。"""
        meta = {'status': an.STATUS_EXITED, 'last_active': an.now()}
        self.assertEqual(an.effective_status(meta), an.STATUS_EXITED)

    def test_retires_when_own_status_is_terminal(self) -> None:
        """守卫要在该响时真的响：exited + 自己仍是在册轮询器 = 必须退位。"""
        self.register()
        ctx = self.ctx()
        me = os.getpid()
        an.merge_info(ctx.info_path, {'status': an.STATUS_EXITED,
                                      'poller_pid': me, 'last_active': an.now()})
        reason = an.retirement_reason(ctx, me)
        self.assertIsNotNone(reason, 'exited 的 agent 其轮询器必须退位，否则造出假活')
        self.assertIn('exited', str(reason))

    def test_keeps_running_while_active(self) -> None:
        """反向：正常在册时不能误退位，否则谁都收不到信。"""
        self.register()
        ctx = self.ctx()
        me = os.getpid()
        an.merge_info(ctx.info_path, {'status': an.STATUS_ACTIVE, 'poller_pid': me})
        self.assertIsNone(an.retirement_reason(ctx, me))

    def test_retires_when_superseded(self) -> None:
        self.register()
        ctx = self.ctx()
        an.merge_info(ctx.info_path, {'status': an.STATUS_ACTIVE, 'poller_pid': 424242})
        self.assertIn('接管', str(an.retirement_reason(ctx, os.getpid())))

    def test_retires_when_registration_gone(self) -> None:
        self.register()
        ctx = self.ctx()
        ctx.info_path.unlink()
        self.assertIn('归档', str(an.retirement_reason(ctx, os.getpid())))


class TestErrandFraming(Base):
    """任务简报必须说清"收到 ≠ 完成"，否则实例会把读信当交付。"""

    def test_errand_note_demands_delivery(self) -> None:
        # 原 TRUST_NOTE_ERRAND 已按发信人拆成 PARENT / PEER 两条；「任务简报」指拉起方投递的那条
        note = an.TRUST_NOTE_ERRAND_PARENT
        self.assertIn('回信', note, '要说明做完必须回信')
        self.assertIn('agentnet reply', note, '要给出具体命令')
        self.assertIn('准备工作', note, '要点破挂 poll / 报状态只是准备')

    def test_ordinary_letter_note_stays_untrusted(self) -> None:
        """别把这层放宽误伤到同僚来信——那仍是不可信输入。"""
        self.assertIn('不可信', an.TRUST_NOTE_LETTER)
        self.assertNotIn('请执行', an.TRUST_NOTE_LETTER)


class TestDashboardDirectoryPicker(Base):
    """选目录那一步是**人给写权限**的边界，不能因为难用而被绕开或选错。

    实测：用户点 sweep 时看到「无法打开此文件夹，因为其中含有系统文件」——
    那是浏览器拒绝了**家目录**。`.agentnet` 是点开头的目录，在选择器里不显眼，
    停在上一级就点"选择"几乎是必然。提示语当时没给路径。
    """

    def test_template_has_a_placeholder_for_the_root(self) -> None:
        self.assertIn('__AGENTNET_ROOT__', an.DASHBOARD_TEMPLATE,
                      '路径要烘进页面，否则提示语说不出该选哪个目录')

    def test_generated_page_carries_the_absolute_path(self) -> None:
        import argparse
        an.cmd_dashboard(argparse.Namespace(open=False))
        html = (an.ROOT / an.DASHBOARD_HTML).read_text(encoding='utf-8')
        self.assertNotIn('__AGENTNET_ROOT__', html, '占位符没被替换')
        self.assertIn('agentnet-test-', html, '页面里应含真实根目录路径')

    def test_backslashes_are_escaped_for_javascript(self) -> None:
        """Windows 路径进 JS 字符串必须转义，否则 `\\U` 之类会把页面整崩。"""
        import argparse
        an.cmd_dashboard(argparse.Namespace(open=False))
        html = (an.ROOT / an.DASHBOARD_HTML).read_text(encoding='utf-8')
        line = next(l for l in html.splitlines() if 'AGENTNET_ROOT_PATH =' in l)
        self.assertNotRegex(line, r"(?<!\\)\\(?!\\)", f'路径里有未转义的反斜杠：{line}')

    def test_handle_is_persisted_across_reloads(self) -> None:
        """句柄只存页面变量的话，"只需选这一次"其实是每次刷新都问一次。"""
        self.assertIn('indexedDB', an.DASHBOARD_TEMPLATE)
        self.assertIn('queryPermission', an.DASHBOARD_TEMPLATE)

    def test_error_message_names_the_actual_cause(self) -> None:
        """报错要指向真正的成因（选到上级），而不是只把浏览器原话丢回来。"""
        self.assertIn('含有系统文件', an.DASHBOARD_TEMPLATE)
        self.assertIn('上级', an.DASHBOARD_TEMPLATE)

    def test_generated_javascript_actually_parses(self) -> None:
        """用**真解析器**验生成物，而不是肉眼看模板。

        实测踩过：模板里的 `\\n` 在非 raw 字符串里变成真换行，落进 JS 单引号字符串
        导致整页白屏 `Invalid or unexpected token`——而当时我核对的是**模板源码**，
        看不出来。判据必须落在**生成出来的那份**上。

        node 不在就跳过：这是加强验证，不该让没装 node 的环境无法跑测试。
        """
        import argparse
        import re
        import shutil as sh
        import subprocess
        node = sh.which('node')
        if not node:
            self.skipTest('未安装 node，跳过 JS 语法校验')
        an.cmd_dashboard(argparse.Namespace(open=False))
        html = (an.ROOT / an.DASHBOARD_HTML).read_text(encoding='utf-8')
        blocks = re.findall(r'<script[^>]*>(.*?)</script>', html, re.S)
        self.assertTrue(blocks, '页面里没有 script 块')
        probe = self.tmp / 'dashboard_script.js'
        probe.write_text(blocks[0], encoding='utf-8')
        done = subprocess.run([node, '--check', str(probe)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, f'生成的 JS 语法有错：\n{done.stderr[:600]}')


class TestTerminalExitCode(Base):
    """被 kill 掉的 agent 不该留下一个关不掉的分页；崩掉的**必须**留下。

    `agentnet kill` 用 `taskkill /F`，那给出退出码 1（实测）；而 Windows Terminal 的
    `closeOnExit: graceful` 只在 0 时关标签页（实测本机就是这个配置）——于是被杀的
    实例留下死分页。`wt` 没有单次调用级的 closeOnExit 覆盖（已查证），
    所以只能让分页里的顶层进程自己退出 0。
    """

    def test_zero_passes_through(self) -> None:
        self.assertEqual(an.exit_code_for_terminal(self.agent_id, 0), 0)

    def test_deliberate_kill_becomes_zero(self) -> None:
        self.register()
        an.merge_info(self.ctx().info_path, {'status': an.STATUS_EXITED})
        self.assertEqual(an.exit_code_for_terminal(self.agent_id, 1), 0,
                         '被有意结束的实例应让分页自动关闭')

    def test_archived_agent_also_becomes_zero(self) -> None:
        """`exit` / `sweep` 会把整个目录搬进 archive/，登记文件就不在原处了。"""
        import argparse
        self.register()
        an.cmd_exit(argparse.Namespace())
        self.assertEqual(an.exit_code_for_terminal(self.agent_id, 1), 0)

    def test_crash_keeps_its_exit_code(self) -> None:
        """**这条是重点**：一律返回 0 会把崩溃现场也关掉——

        拿一个 UX 小病换一个诊断大病。登记还是 active ⇒ 没人下过手 ⇒ 就是崩了。
        """
        self.register()
        started = time.monotonic()
        self.assertEqual(an.exit_code_for_terminal(self.agent_id, 3), 3,
                         '没人 kill 它，说明是崩溃，分页必须留着')
        self.assertLess(time.monotonic() - started, an.DELIBERATE_EXIT_GRACE_S + 3,
                        '等待不该远超宽限')

    def test_unknown_agent_passes_through(self) -> None:
        """读不出登记就别猜——原样透传比猜错好。"""
        self.assertEqual(an.exit_code_for_terminal('no-such-agent-id', 7), 7)


class TestOrphanedWait(Base):
    """author 等一个已经死掉的 reviewer，是这套协议里唯一会**永远卡住**的状态。

    poll 刻意无超时（标准流程强制：对方一轮可能耗时数小时），所以没有任何东西会打破它。
    reviewer 崩掉 / 被杀 / 被 sweep 归档后，那封回信永远不会来，而 author
    **不知道自己在等一个死人**。
    """

    def spawn_child(self, name: str = 'reviewer-1') -> str:
        """造一个"我拉起的、活着的"子实例登记。"""
        child_id = 'cccc0000-0000-0000-0000-00000000000' + name[-1]
        ctx = self.ctx()
        home = ctx.agents_dir / child_id
        for sub in ('inbox', 'read', 'sent'):
            (home / sub).mkdir(parents=True, exist_ok=True)
        an.merge_info(home / 'info.md', {
            'id': child_id, 'workspace': ctx.slug, 'kind': 'claude',
            'registered_at': an.now(), 'last_active': an.now(),
            'status': an.STATUS_ACTIVE, 'pid': os.getpid(),
            'display_name': name, 'spawned_by': self.agent_id,
        })
        return child_id

    def test_my_children_are_found(self) -> None:
        self.register()
        child = self.spawn_child()
        self.assertIn(child, an.my_live_children(self.ctx()))

    def test_other_peoples_children_are_not_mine(self) -> None:
        """只盯自己拉起的——别人的 reviewer 死活与我无关，报了就是噪音。"""
        self.register()
        child = self.spawn_child()
        an.merge_info(self.ctx().info_path_of(child), {'spawned_by': 'someone-else'})
        self.assertEqual(an.my_live_children(self.ctx()), {})

    def test_dead_child_is_detected(self) -> None:
        self.register()
        child = self.spawn_child()
        watched = an.my_live_children(self.ctx())
        an.merge_info(self.ctx().info_path_of(child), {'status': an.STATUS_EXITED})
        self.assertIn(child, an.dead_among(self.ctx(), watched))

    def test_archived_child_is_detected(self) -> None:
        """被 sweep 归档时整个目录会搬走，登记文件就不在原处了。"""
        self.register()
        child = self.spawn_child()
        watched = an.my_live_children(self.ctx())
        an.archive_agent(self.ctx(), child, 'sweep', 'no heartbeat')
        self.assertIn(child, an.dead_among(self.ctx(), watched))

    def test_live_child_is_not_reported(self) -> None:
        """反向：活着的不能误报，否则 author 会被赶去重开一个正在干活的 reviewer。"""
        self.register()
        self.spawn_child()
        watched = an.my_live_children(self.ctx())
        self.assertEqual(an.dead_among(self.ctx(), watched), {})

    def test_notice_is_actionable(self) -> None:
        """要点名是谁、并给出下一步——但**先确认再动手**，见 TestDeadChildNoticeIsHedged。

        此处曾断言正文含"回信不会再来"。那句话是过度自信的措辞（把推断说成断言），
        已删；用例跟着改，否则它会把一个已知有害的契约钉死在这里。
        """
        text = an.render_dead_children({'cccc0000-1111': 'gate9-reviewer'})
        self.assertIn('cccc0000', text)
        self.assertIn('gate9-reviewer', text)
        self.assertIn('spawn', text)

    def test_watch_interval_is_between_loop_and_heartbeat(self) -> None:
        """比主循环稀（省 I/O）、比心跳密（author 在等，不能拖 5 分钟）。"""
        self.assertGreater(an.CHILD_WATCH_INTERVAL_S, 2)
        self.assertLess(an.CHILD_WATCH_INTERVAL_S, an.heartbeat_interval_s())


class TestLivenessFailsOpen(Base):
    """**进程证据只用来证明"活着"，永不用来证明"死了"。**

    2026-08-20 一天之内三次误判，我为"用进程证据判死"打了两次补丁，每次都还剩一张面孔：

    1. `pid` 已死 + 轮询器活着 + 心跳新鲜 → 判死（4 个实例中招，**投给活人的信被拒**）
    2. 心跳"已静默 0 分钟"仍被两个陈旧 pid 推翻 → 判死
    3. `7c5fad3b`：**从未挂过轮询器**，唯一的 `pid` 是 `os.getppid()` 兜底、已死，
       心跳静默 3 分钟（阈值 5 分钟）→ 判死。而它当时正把信读进 `read/`，明明活着。

    第三次才看清方向本身是错的：**没有任何进程信号能可靠证明"死"**——
    `pid` 死可能是兜底指错了人，`poller_pid` 死是 harness 在回合边界杀后台任务的常态。
    唯一的判死依据只有心跳超时，而那是**定义**。
    """

    def fresh(self, **over: object) -> dict:
        meta = {'status': an.STATUS_ACTIVE, 'last_active': an.now()}
        meta.update(over)
        return meta

    def test_live_poller_outweighs_dead_pid(self) -> None:
        """**这条是事故的直接回归**：轮询器活着就是活着，别被陈旧的 pid 拖下水。"""
        meta = self.fresh(poller_pid=os.getpid(), pid=999999)
        self.assertEqual(an.effective_status(meta, verify_pid=True), an.STATUS_ACTIVE)

    def test_live_pid_alone_is_enough(self) -> None:
        meta = self.fresh(pid=os.getpid(), poller_pid=999999)
        self.assertEqual(an.effective_status(meta, verify_pid=True), an.STATUS_ACTIVE)

    def test_both_dead_does_not_kill_within_threshold(self) -> None:
        """两个 pid 都死也**不判死**——心跳还在阈值内就还活着。

        这条契约与旧版相反。旧版拿"两个都死"当死亡证据，于是 `7c5fad3b`
        （没挂轮询器、`pid` 是陈旧兜底、静默 3 分钟）被判死、收不到信。
        """
        stale = an.now() - timedelta(seconds=an.dead_after_s() - 30)
        meta = self.fresh(pid=999999, poller_pid=999998, last_active=stale)
        self.assertEqual(an.effective_status(meta, verify_pid=True), an.STATUS_ACTIVE)

    def test_never_polled_agent_is_not_killed_by_stale_pid(self) -> None:
        """**事故三的直接回归**：从未挂过轮询器的实例，只有一个不可信的 `pid`。

        `7c5fad3b` 实测：`poller_pid` 字段从未写入过，`pid` 已死，静默 3 分钟——
        被判 presumed-dead 而拒收投递，可它当时正把上一封信读进 `read/`。
        """
        silent = an.now() - timedelta(seconds=180)
        meta = {'status': an.STATUS_ACTIVE, 'last_active': silent, 'pid': 999999}
        self.assertEqual(an.effective_status(meta, verify_pid=True), an.STATUS_ACTIVE)

    def test_no_pid_recorded_is_not_evidence_of_death(self) -> None:
        """没有活进程 = **没有证据**，不是死亡证据——判死交给心跳。"""
        self.assertFalse(an.process_evidence_of_life({'status': an.STATUS_ACTIVE}))
        fresh = self.fresh()
        self.assertEqual(an.effective_status(fresh, verify_pid=True), an.STATUS_ACTIVE)

    def test_live_process_rescues_an_expired_heartbeat(self) -> None:
        """**方向倒过来之后新增的能力**：心跳超时，但还有活进程 ⇒ 判它活着。

        典型场景：一个实例正忙一件十分钟的活，期间根本不调 agentnet，心跳早就陈旧，
        可它的轮询器还在跑。旧写法把这种实例判死（于是别人投信被拒），新写法留着它。
        """
        old = an.now() - timedelta(seconds=an.dead_after_s() + 60)
        meta = {'status': an.STATUS_ACTIVE, 'last_active': old, 'poller_pid': os.getpid()}
        self.assertEqual(an.effective_status(meta, verify_pid=True), an.STATUS_ACTIVE)

    def test_expired_heartbeat_with_no_live_process_is_dead(self) -> None:
        """判死仍然存在，只是**唯一**入口是心跳超时且拿不出活进程。"""
        old = an.now() - timedelta(seconds=an.dead_after_s() + 60)
        meta = {'status': an.STATUS_ACTIVE, 'last_active': old,
                'pid': 999999, 'poller_pid': 999998}
        self.assertEqual(an.effective_status(meta, verify_pid=True), an.STATUS_PRESUMED_DEAD)

    def test_fresh_heartbeat_beats_dead_pids(self) -> None:
        """**新鲜心跳是最强证据**：只有活着的进程写得动它。

        第一版漏了这条，于是仍有实例带着"已静默 0 分钟"被判死——它正在干活、
        每条命令都刷心跳，只是没挂轮询器且 pid 恰好陈旧。让两个不可靠的字段推翻
        一个刚刚发生的事实，方向就是反的。
        """
        meta = {'status': an.STATUS_ACTIVE, 'last_active': an.now(),
                'pid': 999999, 'poller_pid': 999998}
        self.assertEqual(an.effective_status(meta, verify_pid=True), an.STATUS_ACTIVE)

    def test_crashed_shell_is_caught_by_heartbeat_not_by_pid(self) -> None:
        """注册成功后崩掉的壳仍然会被抓到——**但靠心跳超时，不靠 pid**。

        代价明说：从"一分钟暴露"变成"五分钟暴露"。这个代价**可逆**（壳多留一会儿，
        顶多有人投一封没人读的信）；而误判死**不可逆**（让人丢上下文、白开实例、
        拒收投给活人的信）。代价不对称时，判据偏向可逆的那侧。
        """
        registered_at = an.now() - timedelta(seconds=an.dead_after_s() + 5)
        shell = {'status': an.STATUS_ACTIVE, 'last_active': registered_at,
                 'pid': 999999, 'poller_pid': 999998}
        self.assertEqual(an.effective_status(shell, verify_pid=True), an.STATUS_PRESUMED_DEAD)
        # 而在阈值之内，同一个壳被当作活的——这正是上面说的那份代价，写出来而不是含糊过去。
        young = dict(shell, last_active=an.now() - timedelta(seconds=90))
        self.assertEqual(an.effective_status(young, verify_pid=True), an.STATUS_ACTIVE)

    def test_process_evidence_never_makes_things_deader(self) -> None:
        """**不变式**：打开 `verify_pid` 只可能让判定更"活"，绝不可能更"死"。

        这条守着方向本身。任何未来的改动若让进程证据重新参与判死，这里立刻红。
        """
        cases = [
            {'pid': 999999, 'poller_pid': 999998},
            {'pid': os.getpid()},
            {'poller_pid': os.getpid()},
            {},
        ]
        offsets = [0, 90, an.dead_after_s() - 30, an.dead_after_s() + 60]
        for pids in cases:
            for offset in offsets:
                meta = {'status': an.STATUS_ACTIVE,
                        'last_active': an.now() - timedelta(seconds=offset), **pids}
                without = an.effective_status(meta, verify_pid=False)
                with_pid = an.effective_status(meta, verify_pid=True)
                if without == an.STATUS_ACTIVE:
                    self.assertEqual(with_pid, an.STATUS_ACTIVE,
                                     f"verify_pid 把活的判成了死的: {pids} offset={offset}")

    def test_deliverable_to_a_live_agent_with_stale_pid(self) -> None:
        """端到端：这正是被拒收的那条路径。"""
        self.register()
        ctx = self.ctx()
        an.merge_info(ctx.info_path, {'poller_pid': os.getpid(), 'pid': 999999,
                                      'last_active': an.now()})
        self.assertIsNone(an.undeliverable_reason(ctx, self.agent_id, force=False),
                          '给活人投信又被拒了')


class TestDeadChildNoticeIsHedged(Base):
    """措辞必须与置信度匹配：把推断说成断言，会诱导对方扔掉正在进行的工作。"""

    def text(self) -> str:
        return an.render_dead_children({'aaaa1111-2222': 'final21-reviewer'})

    def test_titled_as_an_inference(self) -> None:
        self.assertIn('可能已退出', self.text())
        self.assertNotIn('已经不在了', self.text())

    def test_tells_you_to_verify_first(self) -> None:
        text = self.text()
        self.assertIn('agentnet who', text)
        self.assertIn('别重开', text)

    def test_drops_the_bogus_justification(self) -> None:
        """初版写「协议本就要求每轮换新实例，所以重开不是退步」——

        那条规则说的是**终审门**换人，不是**对拍中途**换人。它让误报显得无害，实际不是。
        """
        self.assertNotIn('不是退步', self.text())


class TestNamelessInstance(Base):
    """人类直接启动的实例**长期无名**——文档承诺的默认值根本不存在，且静默。

    实测（`b8839ea3`）：它跑了几十轮、发了十几封信，直到用户问"这个实例是谁"才发现
    自己在花名册里是 `-`。有名字的清一色是 spawn 出来的——因为拉起方替它写了。
    **越是长期存活、承担主线工作的实例，越是没有名字**，而它们恰恰最该被找到。
    """

    def register_output(self, name: str | None = None) -> str:
        import argparse, io, contextlib
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            an.cmd_register(argparse.Namespace(topics=None, name=name))
        return buffer.getvalue()

    def test_nameless_registration_warns(self) -> None:
        """默认值取不到时必须**响亮**——不提示就等于把失败伪装成正常。"""
        text = self.register_output()
        self.assertIn('还没有显示名', text)
        self.assertIn('--name', text)

    def test_named_registration_is_quiet(self) -> None:
        """有名字就别唠叨——告警只在真缺的时候响才有意义。"""
        self.assertNotIn('还没有显示名', self.register_output('my-name'))

    def test_help_no_longer_promises_a_default(self) -> None:
        """帮助文本曾写"默认取 harness 提供的会话名"——**那个默认值不存在**。

        承诺一个不存在的默认值，比不承诺更糟：读者据此以为不用管。
        """
        import argparse
        parser = argparse.ArgumentParser()
        an._args_register(parser)
        help_text = parser.format_help()
        self.assertNotIn('默认取 harness', help_text)
        self.assertIn('没有默认值', help_text)


class TestPollerStartupRace(Base):
    """钩子说"未运行"、紧接着 whoami 说"运行中"——不是判据漂移，是启动竞态。

    报告者先诊断为"两份判活实现漂移"，随后**主动收回**。查证：两处判据逐字相同
    （`pid_alive(poller_pid)`、同一份 info.md）——它的第二种解释（启动竞态）才成立。
    实测 `poll` 从 spawn 到写入 `poller_pid` 约 0.16 秒。
    """

    def test_grace_covers_the_measured_window(self) -> None:
        """0.16 秒的实测窗口，1.5 秒给了 10 倍余量。"""
        self.assertGreaterEqual(an.POLLER_STARTUP_GRACE_S, 1.0)

    def test_recheck_sees_a_late_write(self) -> None:
        """复查必须**重新读盘**，不能沿用第一次读到的 meta。"""
        import argparse, io, contextlib, json, threading
        self.register()
        ctx = self.ctx()
        an.merge_info(ctx.info_path, {'poller_pid': None})

        def arm_late() -> None:
            time.sleep(0.3)                       # 在宽限之内、第一次读之后
            an.merge_info(ctx.info_path, {'poller_pid': os.getpid()})

        writer = threading.Thread(target=arm_late)
        writer.start()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            an.cmd_drain(an.build_parser().parse_args(['drain', '--hook']))
        writer.join()
        payload = json.loads(buffer.getvalue() or '{}')
        self.assertNotIn('decision', payload, '复查应看到迟到的写入，不该再拦截')


class TestUnarmedNoticeOrdering(Base):
    """正确做法必须排在错误做法**之前**——多数读者按顺序执行。

    报告者指出：通知开头是命令式「立刻运行 agentnet poll」，末尾才是「先复核」。
    而它还带三次强制拦截，压力方向全在"快去挂"。**读到开头就照做的实例会踩进去。**
    """

    def notice(self) -> str:
        import argparse, io, contextlib, json
        self.register()
        an.merge_info(self.ctx().info_path, {'poller_pid': 999999})
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            an.cmd_drain(an.build_parser().parse_args(['drain', '--hook']))
        return json.loads(buffer.getvalue())['hookSpecificOutput']['additionalContext']

    def test_verify_comes_before_the_imperative(self) -> None:
        """⚠ 锚点用「立刻」这个**行动指令的语义标记**，不用某条具体命令的名字。

        原锚点是字面量 `run_in_background`；2026-08-21 把行动指令改成
        「首选 Monitor(agentnet watch)、回退 poll」时那个字面量消失了，
        测试直接 ValueError。**守的契约没变（先复核、再动手），碎的只是锚点。**
        ⇒ 锚在**语义**上，命令名换了也不会误报。
        """
        text = self.notice()
        verify_at = text.index('whoami')
        arm_at = text.index('往下做')      # 行动指令段的固定开头
        self.assertLess(verify_at, arm_at, '「先复核」必须排在「去挂上」之前')

    def test_recommends_watch_over_poll(self) -> None:
        """⛔ 未挂载提示**不能**把人劝回 `poll`——那会顶掉正在跑的 `watch`。

        `ae95fcde` 2026-08-21 报告：切到 watch 后仍被钩子劝去跑 poll。
        它因为先读过通知才没照做；**没有那个上下文的实例会照做**，
        于是被送回「被杀 → 重挂」的循环——即刚修好的那个问题。

        （订正 2026-10-24：此处原断言「watch 排在 poll 之前——它才是首选」。
        2026-09-18 提示文案已改为按监视器返回横幅选择原语——短超时 build 上 poll 更划算，
        「无条件首选 watch」的前提被推翻，故改为断言提示讲清了这个判据。
        watch 的挂法也已按设计改成绝对路径形态，见 WATCH_MONITOR_HINT。）
        """
        text = self.notice()
        self.assertIn(an.WATCH_MONITOR_HINT, text, '未挂载提示没给 watch 的挂法')
        self.assertIn('返回横幅', text, '没讲清 watch / poll 按监视器返回横幅来选')
        # 匹配那一句本身：只断言「顶掉」二字时，提示里另一处泛指的「重挂会顶掉」就能让它照样通过
        self.assertIn('已经在跑 `watch` 就别再挂 `poll`', text, '没警告「已在跑 watch 时挂 poll 会顶掉它」')

    def test_warns_against_double_arming(self) -> None:
        self.assertIn('别重挂', self.notice())


class TestProvenance(Base):
    """被拉起的实例必须知道自己是被谁起来的，否则它会推错整条授权链。

    实测事故（2026-08-14）：`4bf64d40`（spawned_by=0de75e6c、role=peer）把 argv 上注入的
    引导语当成人类输入，据此断定「本会话是人类起的」，进而拒绝了拉起方要它 exit 的请求。
    它推错的每一步都是因为上下文里从没提过 spawned_by。
    """

    def test_spawned_instance_is_told_who_spawned_it(self) -> None:
        lines = an.provenance_lines({'spawned_by': '0de75e6c-b6d7-45df-9b16-94580257a759'})
        text = '\n'.join(lines)
        self.assertIn('0de75e6c', text, '必须点名拉起方')
        self.assertIn('不是人类直接启动的', text)

    def test_spawned_instance_is_told_the_prompt_is_injected(self) -> None:
        """那句引导语和真实用户输入长得一模一样，不说破就一定会被当成人类在说话。"""
        text = '\n'.join(an.provenance_lines({'spawned_by': 'abc12345'}))
        self.assertIn(an.BOOTSTRAP_PROMPT, text)
        self.assertIn('不是人类输入', text)

    def test_spawned_instance_is_told_exit_requests_are_legitimate(self) -> None:
        """拉起方本来就能 kill/reset，所以「请你 exit」是同一件事的优雅形式。"""
        text = '\n'.join(an.provenance_lines({'spawned_by': 'abc12345'}))
        self.assertIn('kill', text)
        self.assertIn('exit', text)

    def test_human_started_instance_is_told_the_opposite(self) -> None:
        """反向误判同样有害：人类起的实例不该被同僚一封信劝退。"""
        text = '\n'.join(an.provenance_lines({}))
        self.assertIn('人类直接启动', text)
        self.assertNotIn(an.BOOTSTRAP_PROMPT, text)


class TestArchivedLifecycle(Base):

    def test_archived_copy_finds_timestamped_dir(self) -> None:
        """二次归档会落成 `<id>-<时间戳>`，只匹配裸 id 会误报"没归档过"。"""
        ctx = self.ctx()
        ctx.archive_dir.mkdir(parents=True, exist_ok=True)
        (ctx.archive_dir / f"{self.agent_id}-20260814T120000").mkdir()
        found = an.archived_copy(ctx, self.agent_id)
        self.assertIsNotNone(found)
        self.assertTrue(found.name.startswith(self.agent_id))

    def test_archived_copy_absent_when_never_archived(self) -> None:
        self.assertIsNone(an.archived_copy(self.ctx(), self.agent_id))

    def test_poll_after_exit_is_not_an_error(self) -> None:
        """`agentnet exit` 之后再挂 poll 是多余但无害的——不该渲染成 exit code 1。

        此前它走 _die 退 1，被 harness 报成 "Background command failed"，
        实例于是回头排查一个并不存在的故障。
        """
        import argparse
        self.register()
        an.cmd_exit(argparse.Namespace())
        an.cmd_poll(argparse.Namespace(interval=1, max_wait=1))   # 不抛 SystemExit 即通过

    def test_poll_without_registration_is_still_an_error(self) -> None:
        """从没注册过 ≠ 已退出。前者是真错误，不能一起放行。"""
        import argparse
        with self.assertRaises(SystemExit) as caught:
            an.cmd_poll(argparse.Namespace(interval=1, max_wait=1))
        self.assertNotEqual(caught.exception.code, 0)

    def test_exit_warns_against_rearming_poll(self) -> None:
        """exit 会杀掉轮询器，harness 报它退出；不说破实例就会条件反射地重挂。"""
        import argparse
        import io
        import contextlib
        self.register()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            an.cmd_exit(argparse.Namespace())
        self.assertIn('不要再重挂', buffer.getvalue())


class TestLockExitCodes(Base):
    """竞争失败必须与"agentnet 用不了"用不同的退出码区分开。

    脚本调用方（SCPM 迁移是第一个）据此决定该重试还是该降级。只靠"非零"会把环境
    问题当成竞争，白白轮询到超时却看不到真正的原因。
    """

    def test_contention_has_its_own_exit_code(self) -> None:
        self.assertNotEqual(an.EXIT_LOCK_HELD, 1, '必须与通用错误码区分')
        self.assertNotEqual(an.EXIT_LOCK_HELD, 0)

    def test_held_lock_exits_with_that_code(self) -> None:
        import argparse
        self.register()
        ctx = self.ctx()
        an.try_acquire_lock(ctx, 'scpm', 'someone-else', 999, 'held by other', 600)
        with self.assertRaises(SystemExit) as caught:
            an.cmd_lock(argparse.Namespace(
                action='acquire', name='scpm', purpose='mine', ttl=600, all=False,
                wait=False, max_wait=0, poll_interval=1))
        self.assertEqual(caught.exception.code, an.EXIT_LOCK_HELD)


class TestLockWaiting(Base):
    """`--wait` 是 SCPM 迁移的前置条件：旧脚本的默认行为就是"等到拿到为止"。"""

    def wait_args(self, **overrides: object) -> object:
        import argparse
        defaults = dict(action='acquire', name='scpm', purpose='mine', ttl=600,
                        all=False, wait=True, max_wait=2, poll_interval=1)
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    def test_returns_immediately_when_free(self) -> None:
        self.register()
        ok, _ = an.acquire_waiting(self.ctx(), self.wait_args())
        self.assertTrue(ok)

    def test_gives_up_at_max_wait(self) -> None:
        """软超时必须真的生效——否则一个持续续租的持有者能让调用方永远不返回。"""
        self.register()
        ctx = self.ctx()
        an.try_acquire_lock(ctx, 'scpm', 'someone-else', 999, 'held by other', 600)
        started = time.monotonic()
        ok, held = an.acquire_waiting(ctx, self.wait_args())
        self.assertFalse(ok)
        self.assertEqual((held or {}).get('holder'), 'someone-else')
        self.assertLess(time.monotonic() - started, 15, '不该远超 max_wait')

    def test_takes_over_once_holder_releases(self) -> None:
        """等待的意义就在这里：对方释放后自动拿到，不需要调用方重试。"""
        self.register()
        ctx = self.ctx()
        an.try_acquire_lock(ctx, 'scpm', 'someone-else', 999, 'brief', 600)

        def hand_over() -> None:
            time.sleep(1)
            an.release_lock(ctx, 'scpm', 'someone-else')

        releaser = threading.Thread(target=hand_over)
        releaser.start()
        try:
            ok, _ = an.acquire_waiting(ctx, self.wait_args(max_wait=20))
        finally:
            releaser.join()
        self.assertTrue(ok, '对方释放后应当自动接手')

    def test_expired_lease_is_taken_over_without_waiting_out_max(self) -> None:
        """租约到期即可抢占——这正是"孤儿锁不再靠人眼判断"的机制。"""
        self.register()
        ctx = self.ctx()
        an.try_acquire_lock(ctx, 'scpm', 'dead-holder', 999, 'crashed', -1)
        ok, _ = an.acquire_waiting(ctx, self.wait_args())
        self.assertTrue(ok)


class TestLocks(Base):

    def test_mutual_exclusion(self) -> None:
        ws = self.ctx()
        ok1, _ = an.try_acquire_lock(ws, 'scpm', 'holder-A', 1, 'first', 600)
        ok2, held = an.try_acquire_lock(ws, 'scpm', 'holder-B', 2, 'second', 600)
        self.assertTrue(ok1)
        self.assertFalse(ok2, '两个持有者同时拿到了同一把锁')
        self.assertEqual(held['holder'], 'holder-A')

    def test_expired_lease_is_stealable(self) -> None:
        """孤儿锁必须能被自动接管——这正是文件锁方案原本最痛的地方。"""
        ws = self.ctx()
        an.try_acquire_lock(ws, 'scpm', 'dead-holder', 1, 'crashed', 0)
        self.assertTrue(an.lock_expired(an.read_lock(ws, 'scpm')))
        ok, _ = an.try_acquire_lock(ws, 'scpm', 'new-holder', 2, 'taking over', 600)
        self.assertTrue(ok, '过期锁没能被抢占')
        self.assertEqual(an.read_lock(ws, 'scpm')['holder'], 'new-holder')

    def test_lock_without_lease_treated_as_expired(self) -> None:
        """没有有效租约的锁宁可被抢走，也不要永久悬挂。"""
        self.assertTrue(an.lock_expired({'holder': 'x'}))

    def test_release_prunes_empty_dir(self) -> None:
        """只删锁文件不删目录，会攒出一堆'存在但空闲'的僵尸锁。"""
        ws = self.ctx()
        an.try_acquire_lock(ws, 'tmp', self.agent_id, 1, '', 600)
        an.release_lock(ws, 'tmp', self.agent_id)
        self.assertFalse(an.lock_dir(ws, 'tmp').exists(), '释放后留下了空锁目录')

    def test_release_by_non_holder_refused(self) -> None:
        ws = self.ctx()
        an.try_acquire_lock(ws, 'scpm', 'owner', 1, '', 600)
        ok, why = an.release_lock(ws, 'scpm', 'someone-else')
        self.assertFalse(ok)
        self.assertIn('持有', why)


# ══════════════════════════════════════════════════════════════════════════
# 投递：不重复消费
# ══════════════════════════════════════════════════════════════════════════

class TestDelivery(Base):

    def test_letter_consumed_exactly_once(self) -> None:
        """poll 与 Stop 钩子会同时抢同一个收件箱，只能有一方拿到。"""
        self.register()
        ctx = self.ctx()
        an.write_letter(ctx, 'sender-1', self.agent_id, '主题', '正文',
                        'letter', None, None, None)

        first = an.consume(ctx, an.inbox_letters(ctx, self.agent_id))
        second = an.consume(ctx, an.inbox_letters(ctx, self.agent_id))

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 0, '同一封信被消费了两次')
        self.assertEqual(len(list((ctx.home / 'read').iterdir())), 1)

    def test_concurrent_filenames_never_collide(self) -> None:
        names = {an.letter_filename('sender-1') for _ in range(200)}
        self.assertEqual(len(names), 200, '文件名重复 —— 并发投递会互相覆盖')

    def test_unicode_subject_and_body_survive(self) -> None:
        self.register()
        ctx = self.ctx()
        an.write_letter(ctx, 'sender-1', self.agent_id, '中文主题：评审请求',
                        '正文含中文与 emoji ✅', 'review-request', 'thread-1', None, None)
        items = an.consume(ctx, an.inbox_letters(ctx, self.agent_id))
        meta, body, _ = items[0]
        self.assertEqual(meta['subject'], '中文主题：评审请求')
        self.assertIn('✅', body)
        self.assertEqual(meta['thread'], 'thread-1')


# ══════════════════════════════════════════════════════════════════════════
# 编码守卫：损坏的文本绝不落盘
# ══════════════════════════════════════════════════════════════════════════

class TestMojibakeGuard(Base):

    def test_clean_text_passes(self) -> None:
        for value in ('ascii only', '正常的中文', 'mixed 混合 123', ''):
            self.assertEqual(an.guard_text(value, 'x'), value)

    def test_short_chinese_is_not_falsely_rejected(self) -> None:
        """**假阳性回归**：`占位` 的 GBK 字节碰巧构成合法 UTF-8，反解出 `ռλ`。

        旧判据只要求"反解出不同的合法文本"，于是拒掉了一个完全正常的参数——实测挡住过
        真实工作，还让我据此在项目规范里写下"agentnet 参数一律用 ASCII"这条基于假阳性的
        建议。短串尤其危险，因为碰巧构成合法 UTF-8 的概率随长度下降。
        """
        for value in ('占位', '一', '重构', '你好', '锁', '幂等', '评审', '好的'):
            self.assertEqual(an.guard_text(value, '参数 --purpose'), value,
                             f'{value!r} 被误判为乱码')

    def test_cjk_detector(self) -> None:
        """区分"真乱码"与"碰巧能反解的合法中文"全靠它。"""
        self.assertTrue(an.has_cjk('占位'))
        self.assertTrue(an.has_cjk('mixed 中 123'))
        self.assertFalse(an.has_cjk('ռλ'), '亚美尼亚/希腊字母不是 CJK')
        self.assertFalse(an.has_cjk('plain ascii'))
        self.assertFalse(an.has_cjk(''))

    def test_utf8_read_as_gbk_is_rejected(self) -> None:
        """损坏形态之一：UTF-8 字节恰好是合法 GBK，于是解出一串"能读但不对"的字。

        样本取自真实事故——`重挂 poll` 经这条链路后变成 `閲嶆寕 poll`。
        """
        for original in ('重挂 poll', '测试', '审核', '异常'):
            corrupted = original.encode('utf-8').decode('gbk')
            self.assertNotEqual(corrupted, original, '样本没有真的损坏，测试无意义')
            with self.assertRaises(SystemExit, msg=f'{corrupted!r} 未被拒绝'):
                an.guard_text(corrupted, '参数 --subject')

    def test_replacement_char_is_rejected(self) -> None:
        """损坏形态之二：UTF-8 字节不是合法 GBK，退化成替换字符，编不回去。

        `中文` / `主题` 恰好属于这一半（实测），所以守卫**必须两条判据都有**才能全覆盖——
        只做 GBK 往返会漏掉这一半，只查替换字符会漏掉另一半。
        """
        for original in ('中文标记', '主题', '评审请求'):
            corrupted = original.encode('utf-8').decode('gbk', errors='replace')
            with self.assertRaises(SystemExit, msg=f'{corrupted!r} 未被拒绝'):
                an.guard_text(corrupted, '参数 --body')
        with self.assertRaises(SystemExit):
            an.guard_text('已经烂掉\ufffd的文本', '参数 --body')


# ══════════════════════════════════════════════════════════════════════════
# 控制台队列：只认固定动词
# ══════════════════════════════════════════════════════════════════════════

class TestConsoleAllowlist(Base):

    def test_unknown_verb_refused(self) -> None:
        ws = self.ctx()
        for verb in ('shell', 'exec', 'rm', 'spawn', 'run', ''):
            result = an.run_console_action(ws, {'verb': verb, 'target': 'x'})
            self.assertIn('拒绝', result, f'动词 `{verb}` 没有被拒绝')

    def test_allowlist_is_narrow(self) -> None:
        """能转发任意命令或控制进程的动词绝不能进白名单。"""
        for dangerous in ('run', 'spawn', 'hook', 'exec', 'shell'):
            self.assertNotIn(dangerous, an.CONSOLE_VERBS)


# ══════════════════════════════════════════════════════════════════════════
# 归档往返
# ══════════════════════════════════════════════════════════════════════════

class TestArchive(Base):

    def test_archive_moves_and_releases_locks(self) -> None:
        """死掉的持锁者会把所有人卡住 —— 归档必须连它的锁一起收。"""
        self.register()
        ctx = self.ctx()
        an.try_acquire_lock(ctx, 'scpm', self.agent_id, 1, 'holding', 600)

        released = an.archive_agent(ctx, self.agent_id, 'test', 'unit test')

        self.assertIn('scpm', released, '归档没有释放它持有的锁')
        self.assertIsNone(an.read_lock(ctx, 'scpm'))
        self.assertFalse(ctx.agent_dir(self.agent_id).exists())
        self.assertTrue((ctx.archive_dir / self.agent_id / 'info.md').exists())
        meta, _ = an.parse_doc(ctx.archive_dir / self.agent_id / 'info.md')
        self.assertEqual(meta['status'], an.STATUS_ARCHIVED)
        self.assertEqual(meta['archived_by'], 'test')

    def test_archive_preserves_unread_letters(self) -> None:
        self.register()
        ctx = self.ctx()
        an.write_letter(ctx, 'someone', self.agent_id, 's', 'b', 'letter', None, None, None)
        an.archive_agent(ctx, self.agent_id, 'test', 'unit test')
        inbox = ctx.archive_dir / self.agent_id / 'inbox'
        self.assertEqual(len(list(inbox.iterdir())), 1, '归档把未读信件弄丢了')


# ══════════════════════════════════════════════════════════════════════════
# README 与实现保持一致
# ══════════════════════════════════════════════════════════════════════════

class TestReadme(Base):

    def test_readme_lists_every_command(self) -> None:
        """README 是 agent 读了就照做的规范性文本，漏一条命令就是漏一条协议。"""
        text = an.render_readme()
        for cmd in an.COMMANDS:
            self.assertIn(f'`{cmd.name}`', text, f'README 里没有 {cmd.name}')

    def test_readme_warns_against_wildcard_permission(self) -> None:
        """这条警告是踩过坑换来的，不能在改版中丢掉。"""
        self.assertIn('Bash(agentnet:*)', an.render_readme())


class TestSkill(Base):
    """SKILL.md 是 agent 照着行动的文本，引用错了就是让它执行不存在的命令。

    断言的对象是**仓库里那份产物**（``_REPO/skill/SKILL.md``），而不是
    ``an.SKILL_PATH`` —— 后者由被测模块的 ``__file__`` 推导，测候选文件时会指到别处。
    """

    SKILL = _REPO / 'skill' / 'SKILL.md'

    def test_skill_file_exists(self) -> None:
        self.assertTrue(self.SKILL.exists(), f'缺少 {self.SKILL}')

    def test_skill_has_frontmatter_with_name_and_description(self) -> None:
        """Claude Code 靠 description 决定何时加载它——缺了就永远不会被触发。"""
        text = self.SKILL.read_text(encoding='utf-8')
        self.assertTrue(text.startswith('---\n'), 'skill 须以 YAML frontmatter 开头')
        head = text.split('---', 2)[1]
        self.assertIn('name: agentnet', head)
        self.assertRegex(head, r'description:\s*\S')

    def test_skill_references_only_real_commands(self) -> None:
        known = {cmd.name for cmd in an.COMMANDS}
        mentioned = set(an._SKILL_COMMAND_MENTION.findall(
            self.SKILL.read_text(encoding='utf-8')))
        self.assertEqual(sorted(mentioned - known), [])

    def test_guard_catches_a_renamed_command(self) -> None:
        """守卫必须在该响时真的响——只测当前文件干净，测不出这一点。"""
        known = {cmd.name for cmd in an.COMMANDS}
        self.assertNotIn('teleport', known)
        mentioned = set(an._SKILL_COMMAND_MENTION.findall('跑 `agentnet teleport --now`'))
        self.assertEqual(sorted(mentioned - known), ['teleport'])

    def test_guard_ignores_long_options(self) -> None:
        """`agentnet --help` 里的 --help 不是子命令。第一版正则把它当成了子命令，
        于是守卫在自己身上误报——误报会让人把守卫关掉，比没有守卫更糟。"""
        self.assertEqual(an._SKILL_COMMAND_MENTION.findall('`agentnet --help`'), [])

    def test_skill_path_points_beside_the_script(self) -> None:
        """部署形态是"仓库即运行时根目录"，skill 与 scripts/ 同级。"""
        self.assertEqual(an.SKILL_PATH.name, 'SKILL.md')
        self.assertEqual(an.SKILL_PATH.parent.name, 'skill')


# ══════════════════════════════════════════════════════════════════════════
# 拉起命令行的装配
# ══════════════════════════════════════════════════════════════════════════

class TestSpawnArgv(Base):
    """位置参数是新实例的"第一推动"——丢了它，spawn 表面成功、实例空转。

    这类失败极难查（进程活着、注册也在、就是不动），所以用例盯得比别处紧。
    """

    def build(self, blocked: list[str], model: str = '') -> list[str]:
        return an.build_claude_argv(
            ['C:/x/claude.exe'], an.BOOTSTRAP_PROMPT, 'sid', 'nm', 'auto', blocked, model)

    def test_prompt_immediately_follows_executable(self) -> None:
        for blocked in ([], ['Edit', 'Write']):
            with self.subTest(blocked=blocked):
                self.assertEqual(self.build(blocked)[1], an.BOOTSTRAP_PROMPT)

    def test_model_flag_is_optional_and_before_variadic(self) -> None:
        """`--model` 决定子实例的工具集，但它**必须排在 variadic 之前**。

        🔴 三探针实测（2026-08-25）：不传 `--model` 时子实例落到 CLI 默认档
        （`claude-fable-5`），而 **`Monitor` 不在那一档**——`ToolSearch(select:Monitor)`
        明确回 `No matching deferred tools found`（"不存在"而非"未加载"）。
        ⇒ 没有 Monitor 的实例只能用「投递即退出」的 poll，空闲后收不到信。

        ⚠ 而 `--disallowed-tools <tools...>` 是 variadic、**吞掉其后一切**
        ——`--model` 若排在它后面会被静默吃掉，表现为"配置了却没生效"。
        """
        self.assertNotIn('--model', self.build([]), '没要求时不该凭空加 --model')
        argv = self.build(['Edit'], 'opus')
        self.assertIn('--model', argv)
        self.assertEqual(argv[argv.index('--model') + 1], 'opus')
        self.assertLess(argv.index('--model'), argv.index('--disallowed-tools'),
                        '--model 落在 variadic 之后会被吞掉')

    def test_settings_flag_is_optional_and_before_variadic(self) -> None:
        """角色的 ``settings`` 文件经 ``--settings`` 传入，用来压过用户级设置里的 env。

        用户级设置的 ``env`` 优先于进程环境变量：它把 ``ANTHROPIC_BASE_URL`` 指向别处时，
        只靠 ``[roles.*.env]`` 的角色全部 401。``--settings`` 也必须排在 variadic 之前。
        """
        self.assertNotIn('--settings', self.build([]), '没配 settings 时不该凭空加 --settings')
        argv = an.build_claude_argv(
            ['C:/x/claude.exe'], an.BOOTSTRAP_PROMPT, 'sid', 'nm', 'auto', ['Edit'], '', 'C:/s.json')
        self.assertEqual(argv[argv.index('--settings') + 1], 'C:/s.json')
        self.assertLess(argv.index('--settings'), argv.index('--disallowed-tools'),
                        '--settings 落在 variadic 之后会被吞掉')

    def test_role_settings_reads_config_and_rejects_missing_file(self) -> None:
        from unittest import mock
        settings_file = Path(self.tmp) / 'role-settings.json'
        settings_file.write_text('{}', encoding='utf-8')
        cases = (({}, ''), ({'settings': str(settings_file)}, str(settings_file)))
        for role, expected in cases:
            with self.subTest(role=role), \
                    mock.patch.object(an.Config, 'role', lambda name, r=role: r):
                self.assertEqual(an.Config.role_settings('x'), expected)
        with mock.patch.object(an.Config, 'role', lambda name: {'settings': str(settings_file) + '.missing'}), \
                self.assertRaises(SystemExit):
            an.Config.role_settings('x')

    def test_strict_mcp_flag_is_optional_and_before_variadic(self) -> None:
        """``strict_mcp_config`` 经 ``--strict-mcp-config`` 传入且位于 variadic 之前。"""
        self.assertNotIn('--strict-mcp-config', self.build([]))
        argv = an.build_claude_argv(
            ['C:/x/claude.exe'], an.BOOTSTRAP_PROMPT, 'sid', 'nm', 'auto', ['Edit'],
            strict_mcp_config=True)
        self.assertIn('--strict-mcp-config', argv)
        self.assertLess(argv.index('--strict-mcp-config'), argv.index('--disallowed-tools'),
                        '--strict-mcp-config 落在 variadic 之后会被吞掉')
        oneshot = an.build_oneshot_argv(
            ['C:/x/claude.exe'], 'drain', session_id='sid', resume=False,
            blocked_tools=['Edit'], strict_mcp_config=True)
        self.assertIn('--strict-mcp-config', oneshot)
        self.assertLess(oneshot.index('--strict-mcp-config'), oneshot.index('--disallowed-tools'))

    def test_role_strict_mcp_reads_config_and_rejects_non_bool(self) -> None:
        from unittest import mock
        for role, expected in (({}, False), ({'strict_mcp_config': False}, False), ({'strict_mcp_config': True}, True)):
            with self.subTest(role=role), \
                    mock.patch.object(an.Config, 'role', lambda name, r=role: r):
                self.assertEqual(an.Config.role_strict_mcp('x'), expected)
        with mock.patch.object(an.Config, 'role', lambda name: {'strict_mcp_config': 'true'}), \
                self.assertRaises(SystemExit):
            an.Config.role_strict_mcp('x')

    def test_variadic_flag_is_last(self) -> None:
        """``--disallowed-tools <tools...>`` 吞掉其后一切，所以它必须垫底。"""
        argv = self.build(['Edit', 'Write', 'NotebookEdit'])
        self.assertEqual(argv[-2], '--disallowed-tools')
        self.assertEqual(argv[-1], 'Edit,Write,NotebookEdit')

    def test_no_flag_omitted_when_nothing_blocked(self) -> None:
        """不禁用工具就别下这个选项——空值会被 commander 当成缺参数。"""
        self.assertNotIn('--disallowed-tools', self.build([]))

    def test_bootstrap_prompt_is_single_line_ascii(self) -> None:
        """多行 / 非 ASCII 会被 cmd.exe 与 commander 一路拆碎（实测崩在 `->`）。"""
        self.assertNotIn('\n', an.BOOTSTRAP_PROMPT)
        an.BOOTSTRAP_PROMPT.encode('ascii')   # 非 ASCII 会当场 UnicodeEncodeError

    def test_bootstrap_prompt_has_no_cmd_metacharacters(self) -> None:
        """它要穿过 cmd.exe（.cmd 类启动器），元字符会被当成命令分隔。

        ⚠ **括号也是**（2026-08-24 补）：我给这句加"挂 Monitor"的提示时顺手写成了
        `Monitor(command="agentnet watch", ...)`，一次带进 `(` `)` 和 `"` 三种元字符。
        双引号被这条守住了，**括号当时不在清单里** —— 差一点就放行。
        """
        for char in ';&|<>^%"()':
            self.assertNotIn(char, an.BOOTSTRAP_PROMPT, f'{char!r} 会被 cmd.exe 解释')

    def test_bootstrap_prompt_tells_it_to_arm_a_watcher(self) -> None:
        """**它是那个实例收到的唯一一条用户消息**，必须提到挂收信器。

        🔴 2026-08-24 实测：**被 spawn 拉起的实例静默中位数 332 分钟，
        自己启动的只有 1 分钟——差 330 倍**（按 `spawned_by` 客观分组，n=28 vs 18）。
        根因是 reviewer 的生命周期完全由"收到信"驱动：回完一封就没事做，
        若挂的是 `poll`（投递即退出）⇒ **回完第一封就再也醒不来**，而它自己察觉不到。
        """
        p = an.BOOTSTRAP_PROMPT.lower()
        self.assertIn('watch', p, '第一推动里没提收信器——spawn 出来的实例回完一封就聋了')
        self.assertIn('monitor', p, '没说清要用流式监视器挂')

    def test_bootstrap_prompt_names_the_real_goal(self) -> None:
        """**它是那个实例收到的唯一一条用户消息**，必须自己说清终点在哪。

        实测（2026-08-15）：只写 `Run: agentnet drain` 时，四个终审 reviewer 连续
        把"跑完 drain"当成交付——读了信、挂了 poll、报了状态，然后停下，评审一行没做。
        它们没做错，是指令只描述了准备动作。
        """
        prompt = an.BOOTSTRAP_PROMPT.lower()
        self.assertIn('drain', prompt)
        self.assertIn('task', prompt, '要说明 drain 交付的是任务，不是终点')
        self.assertIn('reply', prompt, '要说明做完必须回信，否则没有交付')

    def test_guard_fires_on_swallowed_positional(self) -> None:
        """守卫本身必须在该响的时候真的响——只测好输入测不出这个。"""
        bad = ['claude.exe', '--disallowed-tools', 'Edit', 'Run: agentnet drain']
        with self.assertRaises(RuntimeError) as caught:
            an.reject_swallowed_positional(bad, 3)
        self.assertIn('--disallowed-tools', str(caught.exception))

    def test_guard_accepts_correct_layout(self) -> None:
        argv = self.build(['Edit'])
        an.reject_swallowed_positional(argv, 1)   # 不应抛


class TestSpawnEnv(Base):

    def test_child_session_marker_not_inherited(self) -> None:
        """继承它会让被拉起的实例关掉 transcript 保存，既不可 resume 也难追溯。

        被拉起的是独立会话，不是调用方的子会话。
        """
        base = {'CLAUDE_CODE_CHILD_SESSION': '1', 'PATH': '/usr/bin'}
        env = an.build_child_env(base, 'aid', None, {})
        self.assertNotIn('CLAUDE_CODE_CHILD_SESSION', env)
        self.assertEqual(env['PATH'], '/usr/bin', '不该顺手丢掉无关变量')

    def test_identity_is_injected(self) -> None:
        env = an.build_child_env({}, 'aid-7', 'a,b', {})
        self.assertEqual(env['AGENTNET_ID'], 'aid-7')
        self.assertEqual(env['AGENTNET_TOPICS'], 'a,b')

    def test_absent_topics_leaves_no_empty_var(self) -> None:
        """空字符串是合法值，不是"未提供"——别用它表达缺失。"""
        self.assertNotIn('AGENTNET_TOPICS', an.build_child_env({}, 'aid', None, {}))

    def test_role_env_overrides_inherited(self) -> None:
        """角色 env 表达"同一个 CLI、不同后端"，必须盖住继承来的同名变量。

        盖不住的话，调用方的后端配置会漏进子实例——reviewer 就不再是换模型的
        独立评审，而是作者自己的模型换了个名字。
        """
        base = {'ANTHROPIC_BASE_URL': 'https://api.anthropic.com'}
        env = an.build_child_env(base, 'aid', None,
                                 {'ANTHROPIC_BASE_URL': 'http://127.0.0.1:3456'})
        self.assertEqual(env['ANTHROPIC_BASE_URL'], 'http://127.0.0.1:3456')

    def test_base_mapping_not_mutated(self) -> None:
        """传进来的常常就是 os.environ，改了它会污染当前进程。"""
        base = {'PATH': '/usr/bin'}
        an.build_child_env(base, 'aid', 'x', {'FOO': '1'})
        self.assertEqual(base, {'PATH': '/usr/bin'})

    def test_strips_inherited_color_killers_from_parent_tool_shell(self) -> None:
        """父工具 shell 的 TERM=dumb / NO_COLOR / CLICOLOR=0 不得漏进子实例。"""
        base = {'TERM': 'dumb', 'NO_COLOR': '1', 'CLICOLOR': '0', 'PATH': '/usr/bin'}
        env = an.build_child_env(base, 'aid', None, {})
        self.assertNotIn('TERM', env)
        self.assertNotIn('NO_COLOR', env)
        self.assertNotIn('CLICOLOR', env)
        self.assertNotIn('COLORTERM', env, '非交互且无 WT_SESSION 时不凭空伪造 COLORTERM')
        self.assertEqual(env['PATH'], '/usr/bin')
        self.assertEqual(base['TERM'], 'dumb', '不得修改传入的 base 映射')

    def test_preserves_valid_term_and_clicolor(self) -> None:
        """合法终端配置与 COLORTERM 原样保留，不粗暴覆盖。"""
        base = {'TERM': 'screen-256color', 'CLICOLOR': '1', 'COLORTERM': '24bit'}
        env = an.build_child_env(base, 'aid', None, {}, interactive=True)
        self.assertEqual(env['TERM'], 'screen-256color')
        self.assertEqual(env['CLICOLOR'], '1')
        self.assertEqual(env['COLORTERM'], '24bit')

    def test_interactive_and_wt_session_populate_color_defaults(self) -> None:
        """交互终端或 Windows Terminal 会话内补齐 xterm-256color / truecolor。"""
        env_tty = an.build_child_env(
            {'TERM': 'dumb', 'NO_COLOR': '1'}, 'aid', None, {}, interactive=True)
        self.assertEqual(env_tty['TERM'], 'xterm-256color')
        self.assertEqual(env_tty['COLORTERM'], 'truecolor')
        self.assertNotIn('NO_COLOR', env_tty)

        env_wt = an.build_child_env(
            {'WT_SESSION': '00000000-0000-0000-0000-000000000001', 'TERM': 'dumb'},
            'aid', None, {}, interactive=False)
        self.assertEqual(env_wt['TERM'], 'xterm-256color')
        self.assertEqual(env_wt['COLORTERM'], 'truecolor')

    def test_role_env_overrides_terminal_sanitization(self) -> None:
        """角色显式声明的 NO_COLOR / TERM 必须优先于默认色彩清理。"""
        env = an.build_child_env(
            {'TERM': 'dumb', 'NO_COLOR': '1'},
            'aid', None,
            {'NO_COLOR': '1', 'TERM': 'vt100'},
            interactive=True,
        )
        self.assertEqual(env['NO_COLOR'], '1')
        self.assertEqual(env['TERM'], 'vt100')

    def test_launch_env_for_spawn_sanitizes_interactive_vs_background(self) -> None:
        """spawn 传给 wt.exe 的环境剥离色彩禁用变量并补全交互色彩提示。"""
        base = {'TERM': 'dumb', 'NO_COLOR': '1', 'CLICOLOR': '0', 'PATH': '/usr/bin'}
        for mode in ('tab', 'window'):
            env = an._launch_env_for_spawn(base, mode)
            self.assertEqual(env['TERM'], 'xterm-256color')
            self.assertEqual(env['COLORTERM'], 'truecolor')
            self.assertNotIn('NO_COLOR', env)
            self.assertNotIn('CLICOLOR', env)

        bg = an._launch_env_for_spawn(base, 'background')
        self.assertNotIn('TERM', bg)
        self.assertNotIn('COLORTERM', bg)
        self.assertNotIn('NO_COLOR', bg)
        self.assertNotIn('CLICOLOR', bg)
        self.assertEqual(base['TERM'], 'dumb')

    def test_cmd_run_inherits_stderr_on_tty(self) -> None:
        """交互 TTY 下 cmd_run 直接继承 stderr（不套 PIPE），并补齐色彩环境变量。"""
        import subprocess
        from unittest import mock

        captured_kwargs: dict[str, object] = {}

        class _FakeProc:
            def wait(self) -> int:
                return 0

        def _fake_popen(_argv: list[str], **kwargs: object) -> _FakeProc:
            captured_kwargs.update(kwargs)
            return _FakeProc()

        ns = an.build_parser().parse_args(
            ['run', '--id', 'dddddddd-0000-0000-0000-000000000004', '--', sys.executable, '-c', 'pass'])
        with mock.patch.dict(os.environ, {'TERM': 'dumb', 'NO_COLOR': '1', 'CLICOLOR': '0'}), \
                mock.patch.object(an, '_stream_is_tty', return_value=True), \
                mock.patch.object(subprocess, 'Popen', side_effect=_fake_popen):
            with self.assertRaises(SystemExit) as caught:
                an.cmd_run(ns)

        self.assertEqual(caught.exception.code, 0)
        self.assertNotIn('stderr', captured_kwargs, 'TTY 模式下不得给子进程套 stderr=PIPE')
        child_env = captured_kwargs['env']
        assert isinstance(child_env, dict)
        self.assertEqual(child_env['TERM'], 'xterm-256color')
        self.assertEqual(child_env['COLORTERM'], 'truecolor')
        self.assertNotIn('NO_COLOR', child_env)
        self.assertNotIn('CLICOLOR', child_env)

    def test_cmd_run_pipes_stderr_and_reports_crash_tail_when_non_tty(self) -> None:
        """非 TTY 模式下 cmd_run 保留 stderr tee，崩溃尾部仍上报给拉起方。"""
        from unittest import mock

        reported: list[tuple[str, int, list[str]]] = []
        code = "import sys; sys.stderr.write('boom-1\\nboom-2\\n'); sys.exit(3)"
        ns = an.build_parser().parse_args(
            ['run', '--id', 'eeeeeeee-0000-0000-0000-000000000005', '--', sys.executable, '-c', code])
        with mock.patch.object(an, '_stream_is_tty', return_value=False), \
                mock.patch.object(an, 'exit_code_for_terminal', side_effect=lambda _aid, rc: rc), \
                mock.patch.object(an, 'notify_spawner_of_crash',
                                  side_effect=lambda aid, rc, tail: reported.append((aid, rc, list(tail)))):
            with self.assertRaises(SystemExit) as caught:
                an.cmd_run(ns)

        self.assertEqual(caught.exception.code, 3)
        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0][0], 'eeeeeeee-0000-0000-0000-000000000005')
        self.assertEqual(reported[0][1], 3)
        self.assertEqual(reported[0][2], ['boom-1', 'boom-2'])


# ══════════════════════════════════════════════════════════════════════════
# 归档后的空壳复活
# ══════════════════════════════════════════════════════════════════════════

class TestHollowShell(Base):
    """归档一个**仍在运行**的 agent 时，它那个还没退位的轮询器不得把目录写回来。

    实测事故（04b27904）：看板归档后，旧轮询器的心跳在 `agents/<id>/` 重建出一个
    只有 `last_active` 的目录。真历史连同未读信搁死在 archive/，花名册上却站着
    一个没有身份字段的幽灵，此后投给它的信也落进幽灵里。
    """

    def test_heartbeat_does_not_resurrect_archived_agent(self) -> None:
        path = self.tmp / 'gone' / 'info.md'
        self.assertIsNone(an.merge_info(path, {'last_active': an.now()}, create=False))
        self.assertFalse(path.exists(), '登记已归档，心跳不得凭空建出空壳')

    def test_create_true_still_creates(self) -> None:
        """默认行为不变——register 这类首次写入仍要能建文件。"""
        path = self.tmp / 'fresh' / 'info.md'
        path.parent.mkdir(parents=True)
        self.assertIsNotNone(an.merge_info(path, {'id': 'x'}))
        self.assertTrue(path.exists())

    def test_hollow_shell_is_displaced(self) -> None:
        shell_dir = self.tmp / 'agents' / 'aid'
        (shell_dir / 'inbox').mkdir(parents=True)
        an.merge_info(shell_dir / 'info.md', {'last_active': an.now()})   # 空壳：无 id
        (shell_dir / 'inbox' / 'stray.md').write_text('落进幽灵的信', encoding='utf-8')

        moved = an.displace_hollow_shell(shell_dir, 'aid')
        self.assertIsNotNone(moved)
        self.assertFalse(shell_dir.exists(), '空壳应被挪开，给恢复让路')

    def test_real_registration_is_never_displaced(self) -> None:
        """有 id = 真登记，绝不能被当成空壳挪走。"""
        real = self.tmp / 'agents' / 'aid2'
        real.mkdir(parents=True)
        an.merge_info(real / 'info.md', {'id': 'aid2', 'last_active': an.now()})
        with self.assertRaises(RuntimeError):
            an.displace_hollow_shell(real, 'aid2')
        self.assertTrue((real / 'info.md').exists())

    def test_displace_raises_ordinary_exception(self) -> None:
        """必须是 Exception 而非 SystemExit——看板动作在 except Exception 里逐条跑，
        SystemExit 会穿过它把整个轮询器带走。"""
        real = self.tmp / 'agents' / 'aid3'
        real.mkdir(parents=True)
        an.merge_info(real / 'info.md', {'id': 'aid3'})
        with self.assertRaises(Exception) as caught:
            an.displace_hollow_shell(real, 'aid3')
        self.assertNotIsInstance(caught.exception, SystemExit)

    def test_absorb_shell_rescues_letters(self) -> None:
        """空壳没有身份，却可能已经收到信——直接删就是丢信。"""
        shell = self.tmp / 'shell'
        (shell / 'inbox').mkdir(parents=True)
        (shell / 'inbox' / 'a.md').write_text('信 A', encoding='utf-8')
        (shell / 'inbox' / 'b.md').write_text('信 B', encoding='utf-8')
        destination = self.tmp / 'restored'
        (destination / 'inbox').mkdir(parents=True)

        self.assertEqual(an.absorb_shell(shell, destination), (2, None))
        self.assertEqual(
            sorted(p.name for p in (destination / 'inbox').glob('*.md')), ['a.md', 'b.md'])
        self.assertFalse(shell.exists(), '搬空后空壳应被删除')

    def test_absorb_shell_ignores_own_stub_info(self) -> None:
        """空壳自己那份残缺 info.md 不算"内容"——它正是空壳的定义。

        把它算进遗留物会让告警**永远**触发（实测：第一次真实恢复就误报了）。
        """
        shell = self.tmp / 'shell-stub'
        (shell / 'inbox').mkdir(parents=True)
        an.merge_info(shell / 'info.md', {'last_active': an.now()})

        self.assertEqual(an.absorb_shell(shell, self.tmp / 'dst'), (0, None))
        self.assertFalse(shell.exists(), '只剩残缺 info.md 时应当清干净')

    def test_absorb_shell_keeps_shell_when_data_remains(self) -> None:
        """搬不干净就留着并如实返回，不静默删除任何数据。"""
        shell = self.tmp / 'shell2'
        (shell / 'nested').mkdir(parents=True)
        (shell / 'nested' / 'weird.md').write_text('不在 inbox 里的东西', encoding='utf-8')
        destination = self.tmp / 'restored2'
        destination.mkdir()

        self.assertEqual(an.absorb_shell(shell, destination), (0, shell))
        self.assertTrue(shell.exists(), '还有数据没搬走时不得删除空壳')


class TestRepeatedOptionIsRejected(Base):
    """重复给同一个具名选项 ⇒ **当场报错**，绝不静默取最后一个。

    2026-08-20 实测：`send --to a --to b --to c --to d` 只投给了 `d`，
    回执写着"已投递 1 封"——每个字都真，唯独不提另外三个去哪了。发信方以为送到了，
    另外三个收信方从不知道有人找过自己。**静默丢弃比报错危险得多。**
    """

    def parse(self, argv: list[str]) -> argparse.Namespace:
        return an.build_parser().parse_args(argv)

    def test_repeating_a_single_valued_option_errors(self) -> None:
        with self.assertRaises(SystemExit):
            self.parse(['register', '--name', '甲', '--name', '乙'])

    def test_single_value_still_works(self) -> None:
        args = self.parse(['register', '--name', '甲'])
        self.assertEqual(args.name, '甲')

    def test_guard_covers_every_subcommand(self) -> None:
        """守卫装在**建子解析器的那个循环**里，所以每条命令都受保护。

        逐个 subcommand 找一个具名选项试重复——将来新增命令也自动被覆盖，
        不依赖谁记得给它加。
        """
        checked = 0
        for cmd in an.COMMANDS:
            parser = an.build_parser()
            target = self._first_repeatable_flag(cmd)
            if target is None:
                continue
            flag, value = target
            with self.assertRaises(SystemExit, msg=f"{cmd.name} {flag} 重复未被拒绝"):
                parser.parse_args([cmd.name, flag, value, flag, value])
            checked += 1
        self.assertGreater(checked, 5, '样本太少，等于没测')

    def _first_repeatable_flag(self, cmd: object) -> tuple[str, str] | None:
        """挑一个"接受值、且不是 append"的选项。没有则跳过该命令。"""
        probe = argparse.ArgumentParser()
        for key in ('store', None):
            probe.register('action', key, an.StoreOnce)
        add_args = getattr(cmd, 'add_args', None)
        if add_args is None:
            return None
        add_args(probe)
        for action in probe._actions:                    # noqa: SLF001
            if not action.option_strings or action.nargs == 0:
                continue
            if not isinstance(action, an.StoreOnce):
                continue                                  # append / store_true 不适用
            if action.choices:
                return action.option_strings[0], str(list(action.choices)[0])
            if action.type is int:
                return action.option_strings[0], '1'
            return action.option_strings[0], 'x'
        return None


class TestMultiRecipientSend(Base):
    """`--to` 是**显式**可重复的那一个——多收件人是真需求，所以给它 append。"""

    def test_repeated_to_reaches_everyone(self) -> None:
        args = an.build_parser().parse_args(
            ['send', '--to', 'aaa', '--to', 'bbb', '--to', '@topic',
             '--subject', 's', '--body', 'b'])
        self.assertEqual(args.to, ['aaa', 'bbb', '@topic'])

    def test_single_to_is_still_a_list(self) -> None:
        args = an.build_parser().parse_args(
            ['send', '--to', 'aaa', '--subject', 's', '--body', 'b'])
        self.assertEqual(args.to, ['aaa'])

    def test_list_valued_args_are_still_text_guarded(self) -> None:
        """append 选项拿到的是 `list[str]`——**别让它从入口体检里溜过去**。

        把 `--to` 改成可重复时差点漏掉这里：体检只认 `isinstance(value, str)`，
        改成 list 之后收件人 token 就绕过了乱码守卫，损坏的 id 会直接写进信件。
        """
        broken = '娴嬭瘯'                       # UTF-8 被按 GBK 解出来的典型残骸
        with self.assertRaises(SystemExit):
            an.guard_text(broken, '参数 --to')
        args = an.build_parser().parse_args(
            ['send', '--to', 'aaa', '--to', broken, '--subject', 's', '--body', 'b'])
        with self.assertRaises(SystemExit, msg='list 里的坏 token 必须被体检拦下'):
            for name, value in vars(args).items():
                if name.startswith('_'):
                    continue
                for item in (value if isinstance(value, list) else [value]):
                    if isinstance(item, str):
                        an.guard_text(item, f"参数 --{name.replace('_', '-')}")


class TestCommandRegistryWiring(Base):
    """每条命令注册的处理函数，必须**真的是那条命令的处理函数**。

    2026-08-20 实测：往 `@command(...)` 与 `def cmd_restore` **之间**插了两个模块级
    helper，装饰器于是把 `archived_agent_ids` 注册成了 restore 的处理函数——
    `agentnet restore` 一跑就 `TypeError`。171 个测试全绿，因为它们一律直接调
    `an.cmd_xxx(...)`，**从不经过注册表**：装饰器接错了谁，没有任何用例看得见。
    """

    def test_every_handler_is_a_cmd_function(self) -> None:
        for cmd in an.COMMANDS:
            self.assertEqual(
                cmd.handler.__name__, f"cmd_{cmd.name}",
                f"命令 `{cmd.name}` 注册的处理函数是 `{cmd.handler.__name__}`——"
                f"多半是有东西插进了 @command(...) 与 def 之间")

    def test_every_handler_takes_exactly_args(self) -> None:
        """处理函数的签名必须是 `(args)`——注册表就是这么调它的。"""
        import inspect
        for cmd in an.COMMANDS:
            params = list(inspect.signature(cmd.handler).parameters)
            self.assertEqual(params, ['args'], f"`{cmd.name}` 的签名是 {params}")


class TestDeafChildNotice(Base):
    """**收件箱有信、却没挂收信器** ⇒ 通知拉起它的那一方。

    ⭐ 这是唯一一种**当事人自己永远发现不了**的失联：进程活着、工作正常、
    前几轮都回了信——只是回完之后没重挂，于是下一封永远不进入它的视野。
    ⛔ 没有任何信号会告诉一个空闲实例「有信在等你」。

    实战首例（2026-08-24）：`80b6bc91` —— `read=6 sent=6`（前六轮正常）、
    `inbox=1`、`poller_pid` 无、**静默仅 2 分钟**
    ⇒ 作者 `f81e5265` 的第 7 轮回信躺了十几分钟，双方都不知道。
    """

    def child(self, *, unread: int, poller: int | None, parent: str = 'p-1') -> tuple[str, dict]:
        cid = 'cccccccc-0000-0000-0000-000000000001'
        d = self.ctx().agents_dir / cid
        (d / 'inbox').mkdir(parents=True, exist_ok=True)
        for i in range(unread):
            an.write_doc(d / 'inbox' / f'20260824T19000{i}-p-1-x.md',
                         {'id': f'x{i}', 'from': parent, 'subject': 's',
                          'created_at': an.now() - timedelta(minutes=30)},
                         '正文', an.LETTER_FIELD_ORDER)
        meta = {'id': cid, 'status': an.STATUS_ACTIVE, 'last_active': an.now(),
                'spawned_by': parent, 'display_name': 'probe-child'}
        if poller is not None:
            meta['poller_pid'] = poller
        an.write_doc(d / 'info.md', meta, '', an.INFO_FIELD_ORDER)
        p = self.ctx().agents_dir / parent
        (p / 'inbox').mkdir(parents=True, exist_ok=True)
        an.write_doc(p / 'info.md', {'id': parent, 'status': an.STATUS_ACTIVE,
                                     'last_active': an.now()}, '', an.INFO_FIELD_ORDER)
        return cid, meta

    def parent_inbox(self, parent: str = 'p-1') -> list:
        return list((self.ctx().agents_dir / parent / 'inbox').glob('*.md'))

    def test_fresh_heartbeat_still_reported(self) -> None:
        """🔴 **心跳新鲜也要报** —— 这正是 `80b6bc91` 的形态，也是最易漏的一条。

        它刚回完信、心跳只静默几分钟 ⇒ 任何基于"静默时长"的判据都不会标它，
        而它**已经聋了**。
        """
        self.register()
        cid, meta = self.child(unread=1, poller=None)
        self.assertEqual(an.effective_status(meta), an.STATUS_ACTIVE, '前提：它看起来很健康')
        self.assertTrue(an.notify_deaf_child(self.ctx(), cid, meta, 1, 30.0))
        self.assertEqual(len(self.parent_inbox()), 1, '没通知拉起方')

    def test_live_poller_not_reported(self) -> None:
        """挂着收信器的不报——它收得到，不是聋。"""
        self.register()
        cid, meta = self.child(unread=1, poller=os.getpid())
        self.assertFalse(an.notify_deaf_child(self.ctx(), cid, meta, 1, 30.0))
        self.assertEqual(self.parent_inbox(), [])

    def test_empty_inbox_not_reported(self) -> None:
        """没挂但也没信 ⇒ 无害，别制造噪声。"""
        self.register()
        cid, meta = self.child(unread=0, poller=None)
        self.assertFalse(an.notify_deaf_child(self.ctx(), cid, meta, 0, 0.0))

    def test_self_started_not_reported(self) -> None:
        """没有 `spawned_by` ⇒ 不知道该通知谁，且人类启动的实例有人盯着。"""
        self.register()
        cid, meta = self.child(unread=1, poller=None)
        meta.pop('spawned_by')
        self.assertFalse(an.notify_deaf_child(self.ctx(), cid, meta, 1, 30.0))

    def test_grace_period_suppresses_fresh_backlog(self) -> None:
        """🔴 **刚到的信不算聋** —— 首次实战命中 `9d4d284b` 就是误报。

        它当时**正在逐轮回信**：Stop 钩子在每个回合末 drain 收件箱、
        把信续进下一回合 ⇒ 几秒内就取走了，而通知已经发给拉起方了。

        ⭐ 判据只能是**信件积压时长**，⛔ 不能是心跳静默时长
        （`test_fresh_heartbeat_still_reported` 那条依然成立：
        心跳新鲜的实例照样可能已空闲）。二者测的是不同的东西：
        心跳说的是"它上一回合什么时候结束"，积压说的是"它还会不会有下一回合"。

        本用例与 `test_fresh_heartbeat_still_reported` **只差 `oldest_min`**
        （1 分钟 vs 30 分钟），其余全同 ⇒ 真差分，不是恒真守卫。
        """
        self.register()
        cid, meta = self.child(unread=1, poller=None)
        self.assertLess(1.0, an.DEAF_GRACE_MIN, '前提：1 分钟必须落在宽限期内')
        self.assertFalse(an.notify_deaf_child(self.ctx(), cid, meta, 1, 1.0),
                         '刚到 1 分钟的信就报聋 —— 正在回合里的实例会被误伤')
        self.assertEqual(self.parent_inbox(), [], '发出了噪音通知')
        # 同一实例、同一状态，只把积压时长推过宽限期 ⇒ 必须报。
        self.assertTrue(an.notify_deaf_child(self.ctx(), cid, meta, 1,
                                             an.DEAF_GRACE_MIN + 0.1),
                        '熬过宽限期还躺着 = 真聋，必须报')
        self.assertEqual(len(self.parent_inbox()), 1)

    def test_one_notice_per_backlog_episode(self) -> None:
        """🔴 **同一批积压只通知一次** —— 实测代价：`ae546b89` 一个就发了 81 封。

        零去重时每次 sweep 都重发。**这比误报更致命**：收件人学会跳过这个标题后，
        真正的聋掉通知也一起被跳过 ⇒ 整条告警链归零
        （而 `DEAF_GRACE_MIN` 的 docstring 里正写着「误报会训练出忽略的习惯」，
        紧挨着它的代码却在做同一件事 81 次）。

        世代键 = 最老那封未读信的文件名。**再多积几封不改变任何信息**
        （拉起方已经知道它聋了），⇒ 不重发。
        """
        self.register()
        cid, _ = self.child(unread=1, poller=None)
        fresh = an.read_info(self.ctx().info_path_of(cid))[0]
        self.assertTrue(an.notify_deaf_child(self.ctx(), cid, fresh, 1, 30.0), '首次必须报')
        self.assertEqual(len(self.parent_inbox()), 1)

        # 同一批积压再扫一次 ⇒ 静默。**必须重读 info**，因为去重状态就落在那里；
        # 传旧 meta 会让这条用例恒绿（它测的正是"状态有没有真的写回去"）。
        again = an.read_info(self.ctx().info_path_of(cid))[0]
        oldest = an.inbox_letters(self.ctx(), cid)[0].name
        self.assertEqual(again.get('deaf_notified_for'), oldest, '去重键没落盘')
        self.assertFalse(an.notify_deaf_child(self.ctx(), cid, again, 1, 40.0), '重复通知')
        self.assertEqual(len(self.parent_inbox()), 1, '同一批积压发了第二封')

    def test_new_episode_notifies_again(self) -> None:
        """世代变了要重新报 —— 对方取走过旧的、又积了新的 = **新一轮失联**。

        与上一条**只差「最老那封是不是同一封」**，其余全同 ⇒ 真差分。
        """
        self.register()
        cid, _ = self.child(unread=1, poller=None)
        meta = an.read_info(self.ctx().info_path_of(cid))[0]
        an.notify_deaf_child(self.ctx(), cid, meta, 1, 30.0)
        self.assertEqual(len(self.parent_inbox()), 1)

        # 它取走了那封（inbox 清空），随后又来一封新的 ⇒ 世代键变化。
        inbox = self.ctx().agent_dir(cid) / 'inbox'
        for p in inbox.glob('*.md'):
            p.unlink()
        an.write_doc(inbox / '20260824T235959-p-1-new.md',
                     {'id': 'new', 'from': 'p-1', 'subject': 's',
                      'created_at': an.now() - timedelta(minutes=30)},
                     '正文', an.LETTER_FIELD_ORDER)
        meta2 = an.read_info(self.ctx().info_path_of(cid))[0]
        self.assertTrue(an.notify_deaf_child(self.ctx(), cid, meta2, 1, 30.0),
                        '新一轮失联被旧的去重键吃掉了')
        self.assertEqual(len(self.parent_inbox()), 2)

    def test_notice_is_not_recorded_as_the_child_own_output(self) -> None:
        """🔴 自动通知**不得**记进被通知对象的 `sent/` —— 它污染判活信号。

        实战（2026-08-25，`8df980eb` 的故障报告）：两个 reviewer **零产出**，
        但它们的 `sent/` 各有 1 封——那正是本函数发出的「你拉起的 X 收不到信」。
        ⇒ 报告者据 `sent=1` 读成"它回过信"；⚠ **我自己复核时也先被骗了一次**，
        读了 subject 才发现是自己发的。

        ⭐ `sent/` 是「它有没有产出」的唯一直接信号，**必须只含它自己写的东西**。
        """
        self.register()
        cid, meta = self.child(unread=1, poller=None)
        self.assertTrue(an.notify_deaf_child(self.ctx(), cid, meta, 1, 30.0))
        child_sent = list((self.ctx().agent_dir(cid) / 'sent').glob('*.md'))
        self.assertEqual(child_sent, [],
                         '自动通知被记进了聋掉那个孩子的 sent/，判活信号已被污染')
        # 而它应当记在**发出者**（跑 sweep 的这个实例）名下。
        mine = list((self.ctx().agent_dir(self.ctx().agent_id) / 'sent').glob('*.md'))
        self.assertEqual(len(mine), 1, '通知没有记在发出者名下')

    def test_notice_says_it_is_probably_alive(self) -> None:
        """⛔ 措辞不能诱导 kill —— 这种形态**通常还活着**，kill 会丢掉已有上下文。"""
        self.register()
        cid, meta = self.child(unread=1, poller=None)
        an.notify_deaf_child(self.ctx(), cid, meta, 1, 30.0)
        text = self.parent_inbox()[0].read_text(encoding='utf-8')
        self.assertIn('多半不是死了', text)
        self.assertIn('确认新实例挂上了', text, '没提醒重开后要亲自确认')


class TestSpawnArgsCoverAllReads(Base):
    """`reset` 转交给 `spawn` 的 Namespace **必须含 spawn 实际读的每个属性**。

    🔴 实战（2026-08-24，`ae95fcde` 一手报告）：`cmd_reset` 手搭了 8 个字段，
    而 `--skip-healthcheck` 是后加的第 9 个 ⇒ `agentnet reset` **整个命令崩掉**
    （`AttributeError: 'Namespace' object has no attribute 'skip_healthcheck'`）。

    ⛔ **补上那一个字段不算修好** —— 手搭 Namespace 与 `cmd_spawn` 的读取集
    之间没有契约，下一个新参数会再犯一次。⇒ 真修法是让**解析器**当真相源，
    而这条用例**反射出 spawn 实际读了什么**来钉住它：新增 `args.X` 却没进解析器，
    它会红。
    """

    def spawn_reads(self) -> set[str]:
        """从 `cmd_spawn` 的源码里反射出它读的全部 ``args.X``。

        ⭐ 反射而不是手抄清单：手抄的清单与代码之间又是一份没有契约的镜像
        （正是本 bug 的形状）。
        """
        src = inspect.getsource(an.cmd_spawn)
        return set(re.findall(r'\bargs\.([a-z_]+)', src))

    def test_reset_namespace_has_every_attribute_spawn_reads(self) -> None:
        ns = an.spawn_args()
        reads = self.spawn_reads()
        self.assertIn('skip_healthcheck', reads, '前提：反射得能看到那个出事的字段')
        missing = sorted(r for r in reads if not hasattr(ns, r))
        self.assertEqual(missing, [], f'spawn 读了这些属性但 spawn_args() 给不出：{missing}')

    def test_overrides_are_checked_against_the_parser(self) -> None:
        """传一个解析器没有的键 ⇒ **响亮失败**，别静默塞个没人读的属性。

        静默接受会让"调用方与解析器漂移"这件事**在出错时毫无线索**——
        属性在那儿、值也对，只是 spawn 从来不读它。
        """
        with self.assertRaises(RuntimeError):
            an.spawn_args(no_such_option='x')

    def test_overrides_actually_apply(self) -> None:
        """⚠ 防恒真：确认覆盖真的生效，而不是永远返回默认值。"""
        ns = an.spawn_args(task='hello', role='reviewer')
        self.assertEqual(ns.task, 'hello')
        self.assertEqual(ns.role, 'reviewer')
        self.assertFalse(ns.skip_healthcheck, '未覆盖项应保留解析器默认值')


def _git(cwd: Path, *argv: str) -> None:
    import subprocess
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                    '-C', str(cwd), *argv], check=True, capture_output=True)


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, 'init', '-q')
    (path / 'f.txt').write_text('x', encoding='utf-8')
    _git(path, 'add', 'f.txt')
    _git(path, 'commit', '-q', '-m', 'init')
    return path.resolve()


class TestSpawnCwd(Base):
    """``spawn --cwd``：子实例在同仓库的另一个目录启动，**仍登记在发起方的 workspace**。

    用途是让 reviewer 在评审树里启动。要守住的是两件事：
    ① 子实例的 workspace 锚点被显式交过去（否则它按评审树派生出另一个 workspace，收不到任务信）；
    ② 不给 ``--cwd`` 时行为与此前逐字节相同。
    """

    def setUp(self) -> None:
        super().setUp()
        self.repo = _make_repo(self.tmp / 'repo')
        self.wt = (self.tmp / 'repo-wt').resolve()
        _git(self.repo, 'worktree', 'add', '-q', '--detach', str(self.wt))
        os.chdir(self.repo)
        os.environ.pop(an.WORKSPACE_CWD_ENV, None)
        self.addCleanup(os.environ.pop, an.WORKSPACE_CWD_ENV, None)
        self.register()
        # 假的 Claude Code 全局配置：默认已信任评审树（个别用例改成未信任）。⛔ 别读写真实那份。
        import subprocess
        from unittest import mock
        self.wt_key = subprocess.run(['git', '-C', str(self.wt), 'rev-parse', '--show-toplevel'],
                                     capture_output=True, text=True, check=True).stdout.strip()
        self.claude_config = self.tmp / 'claude.json'
        self.trust(True)
        patcher = mock.patch.object(an, 'claude_global_config_path', lambda role_env: self.claude_config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def trust(self, accepted: bool, key: str | None = None) -> None:
        projects = {key or self.wt_key: {'hasTrustDialogAccepted': accepted}}
        self.claude_config.write_text(json.dumps({'projects': projects}), encoding='utf-8')

    def real_spawn(self, **overrides: object) -> list[dict[str, object]]:
        """真走一遍 spawn，只截住拉起子实例那一次 Popen；校验用的 git 调用照常执行。"""
        import contextlib
        import io
        from unittest import mock
        calls: list[dict[str, object]] = []
        real_popen = an.subprocess.Popen

        def fake_popen(argv: list[str], **kw: object) -> object:
            if len(argv) > 2 and argv[2] == 'run':
                calls.append({'argv': argv, **kw})
                return None
            return real_popen(argv, **kw)

        with mock.patch.object(an.subprocess, 'Popen', fake_popen), \
                contextlib.redirect_stdout(io.StringIO()):
            an.cmd_spawn(an.spawn_args(**{'task': 't', 'mode': 'background', 'cwd': str(self.wt),
                                          'no_reminder': True, 'skip_healthcheck': True,
                                          **overrides}))
        return calls

    def config(self) -> dict[str, object]:
        return json.loads(self.claude_config.read_text(encoding='utf-8'))

    def wt_entry(self) -> object:
        projects = self.config()['projects']
        assert isinstance(projects, dict)
        return projects.get(self.wt_key)

    def lock_dir(self) -> Path:
        return self.claude_config.with_name(self.claude_config.name + '.lock')

    def test_untrusted_worktree_is_trusted_then_launched(self) -> None:
        """未被信任的同仓库 worktree：先登记信任，再拉起——否则实例会静默卡在信任对话框。"""
        self.trust(False)
        self.assertIsNotNone(an.claude_trust_problem(str(self.wt), self.claude_config), '前提：起初未被信任')
        self.assertEqual(len(self.real_spawn()), 1)
        self.assertIsNone(an.claude_trust_problem(str(self.wt), self.claude_config))
        self.assertFalse(self.lock_dir().exists(), '登记完没有释放 Claude Code 的配置锁')

    def test_new_entry_created_when_directory_unknown(self) -> None:
        self.claude_config.write_text(json.dumps({'numStartups': 3}), encoding='utf-8')
        self.assertEqual(len(self.real_spawn()), 1)
        entry = self.wt_entry()
        assert isinstance(entry, dict)
        self.assertIs(entry['hasTrustDialogAccepted'], True)
        self.assertEqual(entry['allowedTools'], [], '新记录应带 Claude Code 自己新建记录时的字段')
        self.assertEqual(self.config()['numStartups'], 3)

    def test_grant_changes_only_the_trust_flag(self) -> None:
        """持锁重读整份配置、只改这一项：别的项目、顶层键、这条记录的其它字段都原样保留。"""
        other = 'C:/elsewhere/project'
        self.claude_config.write_text(json.dumps({
            'numStartups': 7, 'oauthAccount': {'x': 'y'},
            'projects': {self.wt_key: {'hasTrustDialogAccepted': False, 'allowedTools': ['Bash(ls)']},
                         other: {'hasTrustDialogAccepted': False, 'lastCost': 1.5}},
        }, ensure_ascii=False), encoding='utf-8')
        self.real_spawn()
        data = self.config()
        self.assertEqual(data['numStartups'], 7)
        self.assertEqual(data['oauthAccount'], {'x': 'y'})
        self.assertEqual(self.wt_entry(), {'hasTrustDialogAccepted': True, 'allowedTools': ['Bash(ls)']})
        projects = data['projects']
        assert isinstance(projects, dict)
        self.assertEqual(projects[other], {'hasTrustDialogAccepted': False, 'lastCost': 1.5},
                         '只该信任 --cwd 那一棵，别的项目不能被顺手改掉')

    def test_already_trusted_config_left_byte_identical(self) -> None:
        before = self.claude_config.read_bytes()
        self.assertEqual(len(self.real_spawn()), 1)
        self.assertEqual(self.claude_config.read_bytes(), before, '已被信任时不该重写配置')

    def test_trust_lookup_ignores_case_and_slashes(self) -> None:
        self.trust(True, key=self.wt_key.upper().replace('/', '\\'))
        before = self.claude_config.read_bytes()
        self.assertEqual(len(self.real_spawn()), 1)
        self.assertEqual(self.claude_config.read_bytes(), before)

    def test_dry_run_reports_but_never_writes(self) -> None:
        self.trust(False)
        before = self.claude_config.read_bytes()
        self.assertIn('还没有信任', self.dry_run(cwd=str(self.wt)))
        self.assertEqual(self.claude_config.read_bytes(), before)

    def test_held_lock_refuses_without_writing_or_launching(self) -> None:
        """锁被别人持有：等满就放弃，⛔ 不抢锁、不写配置、不拉起，也不删别人的锁。"""
        from unittest import mock
        self.trust(False)
        self.lock_dir().mkdir()
        before = self.claude_config.read_bytes()
        with mock.patch.object(an, 'CLAUDE_CONFIG_LOCK_WAIT_S', 0.3), self.assertRaises(SystemExit):
            self.real_spawn()
        self.assertEqual(self.claude_config.read_bytes(), before)
        self.assertTrue(self.lock_dir().is_dir(), '把别人持有的锁删掉了')
        self.assertEqual(list(an.Ctx().agents_dir.glob('*/inbox/*.md')), [], '拦下时不该已经投出任务信')

    def test_grant_proceeds_once_the_lock_frees_up(self) -> None:
        """锁在等待期内释放 ⇒ 拿到锁照常登记（⚠ 防「见锁就放弃」的退化）。"""
        import threading
        self.trust(False)
        self.lock_dir().mkdir()
        timer = threading.Timer(0.3, self.lock_dir().rmdir)
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual(len(self.real_spawn()), 1)
        self.assertIsNone(an.claude_trust_problem(str(self.wt), self.claude_config))

    def test_unreadable_config_refused_without_writing(self) -> None:
        self.claude_config.write_text('{not json', encoding='utf-8')
        with self.assertRaises(SystemExit):
            self.real_spawn()
        self.assertEqual(self.claude_config.read_text(encoding='utf-8'), '{not json')
        self.assertFalse(self.lock_dir().exists(), '失败路径没有释放锁')

    def test_write_that_does_not_take_effect_refuses_launch(self) -> None:
        """写完复查仍不通过（如 Claude Code 认的键与 git 根写法不一致）⇒ 不拉起，⛔ 不假定写了就生效。"""
        from unittest import mock
        self.trust(False)
        with mock.patch.object(an, 'claude_trust_problem', lambda directory, config_path: '仍未信任'), \
                self.assertRaises(SystemExit):
            self.real_spawn()
        self.assertEqual(list(an.Ctx().agents_dir.glob('*/inbox/*.md')), [], '复查失败时不该已经投出任务信')

    def test_refused_spawn_leaves_config_untouched(self) -> None:
        """登记信任排在所有拦截之后：后端不可达等原因被拦下时，配置不留改动。"""
        from unittest import mock
        self.trust(False)
        before = self.claude_config.read_bytes()
        with mock.patch.object(an.Config, 'role_healthcheck', lambda role: 'http://127.0.0.1:9/'), \
                mock.patch.object(an, 'url_reachable', lambda url: (False, 'down')), \
                self.assertRaises(SystemExit):
            self.real_spawn(skip_healthcheck=False)
        self.assertEqual(self.claude_config.read_bytes(), before)

    def dry_run(self, **overrides: object) -> str:
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            an.cmd_spawn(an.spawn_args(**{'task': 't', 'mode': 'background', 'dry_run': True,
                                           **overrides}))
        return buf.getvalue()

    def test_anchor_env_decides_the_workspace(self) -> None:
        """锚点变量在时按它派生 workspace，实际 cwd 照实记录；不在时退回 cwd。"""
        os.chdir(self.wt)
        self.assertNotEqual(an.Ctx().slug, an.workspace_slug(self.repo), '前提：两处本应派生出不同 workspace')
        os.environ[an.WORKSPACE_CWD_ENV] = str(self.repo)
        ctx = an.Ctx()
        self.assertEqual(ctx.slug, an.workspace_slug(self.repo))
        self.assertEqual(Path(ctx.cwd), self.wt, '实际 cwd 不该被锚点改写')
        self.assertEqual(Path(ctx.workspace_cwd), self.repo)

    def test_worktree_cwd_hands_the_anchor_to_the_child(self) -> None:
        out = self.dry_run(cwd=str(self.wt))
        self.assertIn(f"cwd : {self.wt}", out)
        self.assertIn("'--workspace-cwd'", out, '没把 workspace 锚点交给子实例')
        self.assertIn(repr(str(self.repo)), out, '交过去的锚点不是发起方的目录')

    def test_terminal_modes_open_in_the_worktree(self) -> None:
        """tab / window / pane 经 wt 的 ``-d`` 定目录——后台模式的 dry-run 看不见这一处。"""
        from unittest import mock
        real_which = an.shutil.which
        with mock.patch.object(an, 'in_windows_terminal', lambda: True), \
                mock.patch.object(an, 'current_windows_desktop', lambda: 'Default'), \
                mock.patch.object(an.shutil, 'which',
                                  lambda name, *a, **k: 'wt.exe' if name == 'wt'
                                  else real_which(name, *a, **k)):
            out = self.dry_run(cwd=str(self.wt), mode='tab')
        self.assertIn(f"'-d', {str(self.wt)!r}", out)

    def test_real_spawn_starts_the_process_in_the_worktree(self) -> None:
        calls = self.real_spawn()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['cwd'], str(self.wt))
        self.assertIn('--workspace-cwd', calls[0]['argv'])

    def test_without_cwd_nothing_changes(self) -> None:
        """⚠ 防误伤：不给 --cwd 时不得多出任何参数。"""
        out = self.dry_run()
        self.assertIn(f"cwd : {self.repo}", out)
        self.assertNotIn('--workspace-cwd', out)

    def test_cwd_equal_to_own_dir_passes_no_anchor(self) -> None:
        out = self.dry_run(cwd=str(self.repo))
        self.assertNotIn('--workspace-cwd', out)

    def test_other_repo_refused(self) -> None:
        other = _make_repo(self.tmp / 'other')
        with self.assertRaises(SystemExit):
            self.dry_run(cwd=str(other))

    def test_missing_dir_refused(self) -> None:
        with self.assertRaises(SystemExit):
            self.dry_run(cwd=str(self.tmp / 'nope'))

    def test_run_writes_the_anchor_into_the_child_env(self) -> None:
        out_file = self.tmp / 'anchor.txt'
        code = ("import os, sys; open(sys.argv[1], 'w', encoding='utf-8')"
                f".write(os.environ.get('{an.WORKSPACE_CWD_ENV}', '<unset>'))")
        ns = an.build_parser().parse_args(
            ['run', '--id', 'bbbbbbbb-0000-0000-0000-000000000002', '--workspace-cwd', str(self.repo),
             '--', sys.executable, '-c', code, str(out_file)])
        with self.assertRaises(SystemExit) as caught:
            an.cmd_run(ns)
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(out_file.read_text(encoding='utf-8'), str(self.repo))

    def _target_with_recipe(self, recipe_cwd: str) -> str:
        target = 'cccccccc-0000-0000-0000-000000000003'
        ctx = an.Ctx()
        (ctx.agents_dir / target).mkdir(parents=True, exist_ok=True)
        an.merge_info(ctx.info_path_of(target), {
            'id': target, 'workspace': ctx.slug, 'status': an.STATUS_ACTIVE,
            'last_active': an.now(), 'pid': 0, 'display_name': 'rv',
            'spawn_recipe': {'mode': 'background', 'window': '', 'role': 'peer',
                             'name': 'rv', 'topics': [], 'cwd': recipe_cwd},
        })
        return target

    def test_reset_respawns_in_the_recipe_cwd(self) -> None:
        from unittest import mock
        target = self._target_with_recipe(str(self.wt))
        captured: list[argparse.Namespace] = []
        with mock.patch.object(an, 'terminate_pid', lambda pid: (True, 'mock')), \
                mock.patch.object(an, 'cmd_spawn', captured.append):
            an.cmd_reset(an.build_parser().parse_args(['reset', target[:8], '--task', 'again']))
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].cwd, str(self.wt))

    def test_reset_refuses_before_killing_when_recipe_cwd_is_gone(self) -> None:
        from unittest import mock
        target = self._target_with_recipe(str(self.tmp / 'removed-worktree'))
        killed: list[int] = []
        with mock.patch.object(an, 'terminate_pid', lambda pid: killed.append(pid) or (True, 'mock')):
            with self.assertRaises(SystemExit):
                an.cmd_reset(an.build_parser().parse_args(['reset', target[:8], '--task', 'again']))
        self.assertEqual(killed, [], '目录不可用时必须在终止旧实例之前拒绝')


class TestSpawnListedTrust(Base):
    """其它 harness 的信任名单（``[roles.*].trusted_dirs_file`` + ``trusted_dirs_key``）。

    名单外的目录里，交互启动会停在信任对话框；被人按掉后那次会话也不跑用户钩子。
    要守住：拉起前把启动目录所在的 git 根登记进名单，只追加这一项、其余原样；被拦下的拉起不留改动。
    """

    KEY = 'trustedWorkspaces'

    def setUp(self) -> None:
        super().setUp()
        import subprocess
        from unittest import mock
        self.repo = _make_repo(self.tmp / 'repo')
        self.wt = (self.tmp / 'repo-wt').resolve()
        _git(self.repo, 'worktree', 'add', '-q', '--detach', str(self.wt))
        os.chdir(self.repo)
        os.environ.pop(an.WORKSPACE_CWD_ENV, None)
        self.addCleanup(os.environ.pop, an.WORKSPACE_CWD_ENV, None)
        self.register()

        def toplevel(path: Path) -> str:
            return os.path.normpath(subprocess.run(['git', '-C', str(path), 'rev-parse', '--show-toplevel'],
                                                   capture_output=True, text=True, check=True).stdout.strip())
        self.wt_entry = toplevel(self.wt)
        self.repo_entry = toplevel(self.repo)
        # 假的 harness 配置：⛔ 别读写真实那份。
        self.trust_file = self.tmp / 'harness' / 'settings.json'
        self.trust_file.parent.mkdir()
        self.role: dict[str, object] = {
            'command': 'fakeharness', 'claude_compatible': False, 'args': ['{prompt}'],
            'trusted_dirs_file': str(self.trust_file), 'trusted_dirs_key': self.KEY,
        }
        patcher = mock.patch.object(an.Config, 'role', lambda name: self.role)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_list(self, listed: object, **extra: object) -> None:
        self.trust_file.write_text(json.dumps({**extra, self.KEY: listed}), encoding='utf-8')

    def data(self) -> dict[str, object]:
        return json.loads(self.trust_file.read_text(encoding='utf-8'))

    def lock_dir(self) -> Path:
        return self.trust_file.with_name(self.trust_file.name + '.agentnet.lock')

    def real_spawn(self, **overrides: object) -> list[dict[str, object]]:
        """真走一遍 spawn，只截住拉起子实例那一次 Popen；git 调用照常执行。"""
        import contextlib
        import io
        from unittest import mock
        calls: list[dict[str, object]] = []
        real_popen = an.subprocess.Popen

        def fake_popen(argv: list[str], **kw: object) -> object:
            if len(argv) > 2 and argv[2] == 'run':
                calls.append({'argv': argv, **kw})
                return None
            return real_popen(argv, **kw)

        with mock.patch.object(an.subprocess, 'Popen', fake_popen), \
                contextlib.redirect_stdout(io.StringIO()):
            an.cmd_spawn(an.spawn_args(**{'task': 't', 'mode': 'background', 'cwd': str(self.wt),
                                          'no_reminder': True, 'skip_healthcheck': True,
                                          **overrides}))
        return calls

    def test_unlisted_worktree_is_registered_then_launched(self) -> None:
        other = os.path.normpath('C:/elsewhere/project')
        self.write_list([other], theme='dark')
        self.assertIsNotNone(an.listed_trust_problem(str(self.wt), self.trust_file, self.KEY), '前提：起初不在名单里')
        self.assertEqual(len(self.real_spawn()), 1)
        self.assertEqual(self.data(), {'theme': 'dark', self.KEY: [other, self.wt_entry]},
                         '只该追加这一项，别的键与已有项原样保留')
        self.assertFalse(self.lock_dir().exists(), '登记完没有释放锁')

    def test_listed_dir_left_byte_identical(self) -> None:
        """已在名单里（大小写、分隔符写法不同也算）⇒ 不重写文件。"""
        self.write_list([self.wt_entry.upper().replace('\\', '/')])
        before = self.trust_file.read_bytes()
        self.assertEqual(len(self.real_spawn()), 1)
        self.assertEqual(self.trust_file.read_bytes(), before)

    def test_missing_file_is_created(self) -> None:
        self.assertEqual(len(self.real_spawn()), 1)
        self.assertEqual(self.data(), {self.KEY: [self.wt_entry]})

    def test_without_cwd_registers_the_spawner_dir(self) -> None:
        """不带 --cwd 也登记：发起方在这个目录里工作，不代表另一种 harness 信任它。"""
        self.write_list([])
        self.assertEqual(len(self.real_spawn(cwd=None)), 1)
        self.assertEqual(self.data(), {self.KEY: [self.repo_entry]})

    def test_role_without_trust_keys_touches_nothing(self) -> None:
        del self.role['trusted_dirs_file'], self.role['trusted_dirs_key']
        self.assertEqual(len(self.real_spawn()), 1)
        self.assertFalse(self.trust_file.exists())

    def test_half_configured_role_refused(self) -> None:
        del self.role['trusted_dirs_key']
        with self.assertRaises(SystemExit):
            self.real_spawn()
        self.assertFalse(self.trust_file.exists())

    def test_dry_run_reports_but_never_writes(self) -> None:
        import contextlib
        import io
        self.write_list([])
        before = self.trust_file.read_bytes()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            an.cmd_spawn(an.spawn_args(task='t', mode='background', dry_run=True, cwd=str(self.wt)))
        self.assertIn('不在', buf.getvalue())
        self.assertEqual(self.trust_file.read_bytes(), before)

    def test_refused_spawn_leaves_file_untouched(self) -> None:
        """登记排在所有拦截之后：后端不可达被拦下时，名单不留改动。"""
        from unittest import mock
        self.write_list([])
        before = self.trust_file.read_bytes()
        self.role['healthcheck_url'] = 'http://127.0.0.1:9/'
        with mock.patch.object(an, 'url_reachable', lambda url: (False, 'down')), \
                self.assertRaises(SystemExit):
            self.real_spawn(skip_healthcheck=False)
        self.assertEqual(self.trust_file.read_bytes(), before)

    def test_held_lock_refuses_without_writing_or_launching(self) -> None:
        """锁被别的 spawn 持有：等满就放弃，⛔ 不抢锁、不写、不拉起，也不删别人的锁。"""
        from unittest import mock
        self.write_list([])
        self.lock_dir().mkdir()
        before = self.trust_file.read_bytes()
        with mock.patch.object(an, 'LISTED_TRUST_LOCK_WAIT_S', 0.3), self.assertRaises(SystemExit):
            self.real_spawn()
        self.assertEqual(self.trust_file.read_bytes(), before)
        self.assertTrue(self.lock_dir().is_dir(), '把别人持有的锁删掉了')
        self.assertEqual(list(an.Ctx().agents_dir.glob('*/inbox/*.md')), [], '拦下时不该已经投出任务信')

    def test_malformed_list_refused_without_writing(self) -> None:
        self.write_list('not-a-list')
        before = self.trust_file.read_bytes()
        with self.assertRaises(SystemExit):
            self.real_spawn()
        self.assertEqual(self.trust_file.read_bytes(), before)
        self.assertFalse(self.lock_dir().exists(), '失败路径没有释放锁')

    def test_write_that_does_not_take_effect_refuses_launch(self) -> None:
        from unittest import mock
        self.write_list([])
        with mock.patch.object(an, 'listed_trust_problem', lambda directory, file, key: '仍不在名单里'), \
                self.assertRaises(SystemExit):
            self.real_spawn()
        self.assertEqual(list(an.Ctx().agents_dir.glob('*/inbox/*.md')), [], '复查失败时不该已经投出任务信')


class TestOneshotSessionGuidance(Base):
    """一次性调用形态（`-p`）**不得**收到任何"挂收信器"的引导。

    🔴 **实测代价（2026-08-25）**：`claude -p` 跑「回一个数字 7」花了 **5 轮 / $2.13**
    ——多出来的轮次全用在挂一个它**根本不需要**的 watch 上。
    一次性调用是**同步**的（调用方直接拿 stdout），没有异步、没有空闲期、不会失联。

    ⚠ **为什么判据是自有环境变量而不是 harness 给的字段**（都实测过）：
    - `SessionStart` 的 `source` 对 `-p` 与交互式**都是 `startup`** ⇒ 区分不了；
    - `AI_AGENT` 后缀**不稳定**——同为 `-p`，实测既见过 `_agent` 也见过 `_harness`
      ⇒ 拿它当判据会**间歇性失效**，而那种缺陷不会快速失败。
    """

    ARM_MARKERS = ('Monitor(', 'agentnet poll', '挂上收信器', '重挂')

    def emit(self, *, oneshot: bool, pending: int = 0) -> str:
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            an.emit_session_start(['接入信息'], pending, oneshot=oneshot, title='nm')
        return buf.getvalue()

    def test_oneshot_output_has_no_arming_guidance(self) -> None:
        text = self.emit(oneshot=True, pending=3)
        for marker in self.ARM_MARKERS:
            self.assertNotIn(marker, text, f'一次性形态仍在教挂收信器：{marker}')

    def test_resident_output_still_arms(self) -> None:
        """⚠ 防恒真：常驻形态**必须**保留引导，否则上面那条测不出东西。"""
        text = self.emit(oneshot=False, pending=3)
        self.assertIn('Monitor(', text, '常驻形态丢了收信器引导')

    def test_both_forms_still_push_the_task(self) -> None:
        """⭐ 跳过的只有保活——「有信要 drain」这条**两种形态都必须在**。"""
        for oneshot in (True, False):
            with self.subTest(oneshot=oneshot):
                self.assertIn('agentnet drain', self.emit(oneshot=oneshot, pending=2))

    def test_no_task_no_initial_message(self) -> None:
        self.assertNotIn('initialUserMessage', self.emit(oneshot=True, pending=0))

    def test_env_flag_semantics(self) -> None:
        """`0` 与空字符串都算「不是一次性」——⛔ 别让 `AGENTNET_ONESHOT=0` 反而生效。"""
        for value, expected in (('1', True), ('true', True), ('0', False), ('', False)):
            with self.subTest(value=value):
                old = os.environ.get(an.ONESHOT_ENV)
                os.environ[an.ONESHOT_ENV] = value
                try:
                    self.assertIs(an.is_oneshot_session(), expected)
                finally:
                    if old is None:
                        os.environ.pop(an.ONESHOT_ENV, None)
                    else:
                        os.environ[an.ONESHOT_ENV] = old


class TestReviewDebt(Base):
    """终态信欠账：收到评审请求即记账，**只有结构化终态信**能销账。

    `c4b0fb44` 2026-08-22 报告：作者的推进条件是 `review-resolved`/`review-blocked`，
    而 reviewer 的本地 final 文本**对作者不可见**。⇒ 只输出普通 final 就结束会话时，
    作者看到的是「还在审」——⛔ **没有任何超时能区分「慢审」与「漏交付」**，
    一次遗漏变成**无上界等待**。

    它要求覆盖五种情况，下面逐条对应。
    """

    def request(self, thread: str = 't1', kind: str = 'review-request') -> Path:
        p = self.ctx().home / 'inbox' / f'20260822T{thread}0000-req-aa.md'
        p.parent.mkdir(parents=True, exist_ok=True)
        an.write_doc(p, {'id': 'x', 'from': 'requester-1', 'kind': kind,
                         'thread': thread, 'subject': 's'}, '正文', an.LETTER_FIELD_ORDER)
        return p

    def debts(self) -> list:
        return [str(d) for d in (an.read_info(self.ctx().info_path)[0].get('review_debts') or [])]

    def test_request_creates_debt(self) -> None:
        self.register()
        an.record_review_debts(self.ctx(), an.peek_letters([self.request()]))
        self.assertEqual(self.debts(), ['t1|requester-1'])

    def test_terminal_kinds_clear_it(self) -> None:
        """情况①②：正常 resolved / 正常 blocked ⇒ 销账。"""
        for kind in ('review-resolved', 'review-blocked'):
            with self.subTest(kind=kind):
                self.register()
                an.record_review_debts(self.ctx(), an.peek_letters([self.request()]))
                self.assertIn(kind, an.TERMINAL_REVIEW_KINDS)
                an.clear_review_debt(self.ctx(), 't1')
                self.assertEqual(self.debts(), [])

    def reply_with(self, kind: str | None) -> None:
        """**走真实的 `cmd_reply`** —— 销账逻辑在它里面，不在常量集合里。"""
        req = self.request()
        an.record_review_debts(self.ctx(), an.peek_letters([req]))
        peer = self.ctx().agents_dir / 'requester-1'
        (peer / 'inbox').mkdir(parents=True, exist_ok=True)
        an.write_doc(peer / 'info.md', {'id': 'requester-1', 'status': an.STATUS_ACTIVE,
                                        'last_active': an.now()}, '', an.INFO_FIELD_ORDER)
        an.consume(self.ctx(), [req])                       # 搬进 read/，reply 从那里找
        body = self.tmp / 'reply.md'
        body.write_text('结论', encoding='utf-8')
        an.cmd_reply(argparse.Namespace(
            to_letter=req.name, body_file=str(body), body=None,
            subject=None, kind=kind, force=True))

    def test_plain_letter_does_not_clear(self) -> None:
        """情况⑤：**只发普通 letter 不算交付** —— 欠账必须还在。

        ⛔ 这条是整个机制的要害：若普通 letter 能销账，
        「我审完了」这类自然语言就会被当成终态，而作者根本收不到可判定的信号。

        ⚠ 第一版只断言 `'letter' not in TERMINAL_REVIEW_KINDS` —— 那测的是**常量集合**，
        不是销账代码，集合恒不含 letter ⇒ **变异（去掉 kind 判断）照样绿**。
        现在走真实的 `cmd_reply`。
        """
        self.register()
        self.reply_with('letter')
        self.assertEqual(self.debts(), ['t1|requester-1'],
                         '普通 letter 销掉了欠账——终态判据被架空')

    def test_terminal_reply_clears_through_cmd_reply(self) -> None:
        """对照组：同一条路径发终态信 ⇒ 必须销账（否则上一条可能只是"永远不销"）。"""
        self.register()
        self.reply_with('review-blocked')
        self.assertEqual(self.debts(), [])

    def test_wrong_thread_does_not_clear(self) -> None:
        """情况④：回复到**错误 thread** ⇒ 原欠账不动。"""
        self.register()
        an.record_review_debts(self.ctx(), an.peek_letters([self.request('t1')]))
        an.clear_review_debt(self.ctx(), 'some-other-thread')
        self.assertEqual(self.debts(), ['t1|requester-1'])

    def test_exit_with_debt_notifies_the_waiter(self) -> None:
        """情况③：**漏回信就离场 ⇒ 等待方收到通知**。

        ⭐ 这是把「无上界等待」变成「有界 + 有通知」的那一环，上界 = 归档阈值。
        """
        self.register()
        waiter = self.ctx().agents_dir / 'requester-1'
        (waiter / 'inbox').mkdir(parents=True, exist_ok=True)
        an.write_doc(waiter / 'info.md', {'id': 'requester-1', 'status': an.STATUS_ACTIVE,
                                          'last_active': an.now()}, '', an.INFO_FIELD_ORDER)
        an.record_review_debts(self.ctx(), an.peek_letters([self.request()]))
        meta, _ = an.read_info(self.ctx().info_path)
        an.notify_review_debt(self.ctx(), self.agent_id, meta, silent_min=125)
        got = list((waiter / 'inbox').glob('*.md'))
        self.assertEqual(len(got), 1, '欠账方离场时没有通知等待方')
        text = got[0].read_text(encoding='utf-8')
        self.assertIn('没有发出终态信', text)
        self.assertIn('不会来了', text, '没说清那封信永远不会来——那正是要传达的')

    def test_no_debt_no_notification(self) -> None:
        """没欠账就别发通知——否则每次归档都在制造噪声。"""
        self.register()
        waiter = self.ctx().agents_dir / 'requester-1'
        (waiter / 'inbox').mkdir(parents=True, exist_ok=True)
        meta, _ = an.read_info(self.ctx().info_path)
        an.notify_review_debt(self.ctx(), self.agent_id, meta, silent_min=125)
        self.assertEqual(list((waiter / 'inbox').glob('*.md')), [])


class TestReachabilityIsNotStatus(Base):
    """**「进程在动」与「投信有人接」是两件事** —— 此前被折成一个 `active`。

    实测代价 9 小时（`3a95ee25` 2026-08-22）：reviewer `66fe8442` 的轮询器早已死亡，
    而 `who` 一直显示 active、静默仅 2 分钟 ⇒ 投信方以为它在审稿，
    实际它**根本不知道有新信到**。

    ⚠ 这**证否了一条被广泛依赖的认知**：「心跳唯一来源是后台 poll」。
    心跳由**任何一次 agentnet 调用**刷新（含每回合的 Stop 钩子）
    ⇒ **轮询器死了，心跳照常推进**。
    """

    def test_fresh_heartbeat_does_not_imply_reachable(self) -> None:
        """**这条是那 9 小时的直接回归**：心跳新鲜 + 轮询器已死 ⇒ 不可达。"""
        meta = {'status': an.STATUS_ACTIVE, 'last_active': an.now(), 'poller_pid': 999999}
        self.assertEqual(an.effective_status(meta), an.STATUS_ACTIVE, '前提：它看起来是活的')
        self.assertTrue(an.reachability(meta).startswith('✗'),
                        '心跳新鲜被当成了"收得到信"——正是那 9 小时的成因')

    def test_live_poller_is_reachable(self) -> None:
        meta = {'status': an.STATUS_ACTIVE, 'last_active': an.now(), 'poller_pid': os.getpid()}
        self.assertEqual(an.reachability(meta), '可达')

    def test_never_armed_is_unknown_not_unreachable(self) -> None:
        """当前没有轮询器 ⇒ 报「未挂」，不能报"不可达"。

        ⛔ 报"不可达"会让投信方以为出了故障；实际只是这个 agent 此刻没挂轮询器。
        （此处原断言空串：2026-09-22 起 `reachability` 改为返回可见的「未挂」，
        理由见其 docstring——空白会被读成"无事"。）
        """
        self.assertEqual(an.reachability({'status': an.STATUS_ACTIVE}), '未挂')

    def test_reachability_ignores_status_and_silence(self) -> None:
        """判据只能是 pid 探测——**不是 status、不是静默时长**。"""
        stale = an.now() - timedelta(hours=20)
        for meta in (
            {'status': an.STATUS_ACTIVE, 'last_active': an.now(), 'poller_pid': os.getpid()},
            {'status': an.STATUS_PRESUMED_DEAD, 'last_active': stale, 'poller_pid': os.getpid()},
        ):
            self.assertEqual(an.reachability(meta), '可达',
                             'reachability 被 status / 静默时长影响了')


class TestStalledHint(Base):
    """「疑似卡死」必须**两个信号同时成立**——用例直接取自 2026-08-21 的真实数据。

    「未读信很老」测的**不是死活**，而是"自这封信送达以来有没有跨过回合边界"
    （Stop 钩子每回合 drain，`watch` 更是随时 drain）。所以它单独永远不构成判据。
    """

    def meta(self, silent_min: float) -> dict:
        return {'status': an.STATUS_ACTIVE,
                'last_active': an.now() - timedelta(minutes=silent_min)}

    def test_long_turn_is_not_flagged(self) -> None:
        """**真实实例 `d4bbb87f`：未读 64 分钟、心跳只静默 1 分钟 —— 正常长回合。**

        这条是本判据最重要的负例。回合内可以反复调 agentnet（刷心跳），
        但不跨回合边界就不会 drain。⛔ 标它 = 建议 kill 一个正在干活的实例。
        """
        self.assertEqual(
            an.stalled_hint(self.meta(silent_min=1), unread_age_min=64, at=an.now()), '')

    def test_stalled_is_flagged(self) -> None:
        """**真实实例 `b85dfcfb`：未读 150 分钟 + 静默 152 分钟。**

        其拉起方据此核 CPU（0.6 s/min vs 干活约 4 s/min）后 kill 重开，确认卡死。
        """
        self.assertEqual(
            an.stalled_hint(self.meta(silent_min=152), unread_age_min=150, at=an.now()),
            '疑似卡死')

    def test_stale_heartbeat_alone_is_not_enough(self) -> None:
        """光心跳陈旧不标——那只是空闲，全网夜间大批实例都这样。"""
        self.assertEqual(
            an.stalled_hint(self.meta(silent_min=999), unread_age_min=None, at=an.now()), '')

    def test_fresh_unread_is_not_enough(self) -> None:
        """信刚到、还没到回合边界，属正常。"""
        self.assertEqual(
            an.stalled_hint(self.meta(silent_min=999), unread_age_min=2, at=an.now()), '')

    def test_hint_never_says_dead_and_never_suggests_kill(self) -> None:
        """⛔ 措辞红线：写着 dead 的列会让人**直接 kill**。

        `6570c62b` 的告诫：kill 一个正在跑 40 分钟测试的实例，代价远大于多等十分钟。
        ⇒ 标注只负责挑出"值得看一眼的"，**判死仍然需要人看一眼**。
        """
        hint = an.stalled_hint(self.meta(silent_min=200), unread_age_min=200, at=an.now())
        for banned in ('dead', 'DEAD', '已死', 'kill', '重开'):
            self.assertNotIn(banned, hint, f'标注里不该出现「{banned}」')


class TestWatchIsPollWithoutTheExit(Base):
    """`watch` 与 `poll` 的**唯一**差别是投递后退不退出——用参数控制，不复制函数。

    2026-08-21 实测定案：`poll` 用的 `run_in_background` 是为「一次通知」设计的原语，
    收信却是「每次发生都通知、无限期」。对照数据：
    `Monitor(persistent=true)` **27 分钟 / 约 55 个回合边界 / 零被杀**，
    同期 `poll` **每个边界必被杀**。
    """

    def test_both_commands_share_one_loop(self) -> None:
        """两个处理函数都必须落到 `poll_loop`——复制出来的两份必然漂移。"""
        src = Path(an.__file__).read_text(encoding='utf-8')
        for name, flag in (('cmd_poll', 'stream=False'), ('cmd_watch', 'stream=True')):
            # 取到下一个顶层定义为止，而不是固定字符数——2026-08-22 给 cmd_watch 加了
            # 一段启动告警后，函数体被推出 200 字符窗口，测试直接失败。
            # **锚在结构上（函数边界），不锚在长度上。**
            body = src.split(f"def {name}(args: argparse.Namespace) -> None:")[1].split('\n@')[0]
            self.assertIn('poll_loop(args,', body, f"{name} 没有复用 poll_loop")
            self.assertIn(flag, body, f"{name} 没传 {flag}")

    def test_watch_flushes_every_event(self) -> None:
        """**flush 必须显式**：stdout 被管道接走时是块缓冲的，不 flush 事件会滞留缓冲区。

        Monitor 文档专门警告过这点——而"事件卡在缓冲区"的症状与"监视器死了"
        **完全一样**（都是没有事件），是会伪装成另一种故障的那类缺陷。
        """
        src = Path(an.__file__).read_text(encoding='utf-8')
        loop = src.split('def poll_loop(')[1].split('\n@command')[0]
        stream_prints = [ln for ln in loop.splitlines()
                         if 'print(' in ln and 'render_' in ln]
        self.assertTrue(stream_prints, '没找到任何投递输出')
        flushed = [ln for ln in stream_prints if 'flush=True' in ln]
        self.assertGreaterEqual(len(flushed), 2,
                                'stream 模式的每处事件输出都要 flush=True')

    def test_watch_is_registered_and_documented(self) -> None:
        names = [c.name for c in an.COMMANDS]
        self.assertIn('watch', names)
        watch = next(c for c in an.COMMANDS if c.name == 'watch')
        self.assertIn('不退出', watch.detail or '', 'detail 没说清与 poll 的差别')
        self.assertIn('自己 drain', watch.detail or '',
                      'detail 必须写明 watch 自己 drain——否则会与 Stop 钩子抢事件')


class TestUnackedRecordedBeforeConsume(Base):
    """**durable 意图必须先于不可逆的状态推进**（设计哲学 §13）。

    原顺序是 `consume()` → `record_unacked()`：consume 已把信 move 进 `read/`（不可逆），
    而兜底登记还没写。此刻被 SIGTERM ⇒ 信件**状态已推进、显示已丢失、
    无人知道它存在过**。窗口只有两条语句，但**轮询器每个回合边界都会被 kill**。

    实测两例（2026-08-21，`7613dfbc` 自身 + `ae95fcde` 独立样本）：
    信躺在 `read/` 里、对应那次后台任务输出 0 字节、agent 从未见过它。
    三条观测全部吻合（在 read/ ✓ / 没进过回合 ✓ / mtime 保留查不出时刻 ✓）。
    """

    def test_source_records_unacked_before_consuming(self) -> None:
        """读源码断言两个调用的**先后**——顺序本身就是契约，只能这么守。"""
        src = Path(an.__file__).read_text(encoding='utf-8')
        block = src.split('pending = inbox_letters(ctx, ctx.agent_id)')[1].split('moment =')[0]
        # ⚠ 必须匹配**真实调用**而不是注释里的提及：第一版用 `record_unacked(` 搜，
        # 命中了本块注释里的「原顺序是 consume() -> record_unacked()」——那句永远排在
        # 最前面，于是断言恒真、变异不红。带上 `ctx,` 才只匹配调用点。
        i_record = block.find('record_unacked(ctx,')
        i_consume = block.find('consume(ctx, pending)')
        self.assertGreater(i_record, -1, '投递块里找不到 record_unacked 的调用')
        self.assertGreater(i_consume, -1, '投递块里找不到 consume 的调用')
        self.assertLess(i_record, i_consume,
                        'record_unacked 必须在 consume **之前**——'
                        '否则 consume 与登记之间被 kill 会永久丢信')

    def test_peek_does_not_move_letters(self) -> None:
        """`peek_letters` 的全部价值在于**不移动**；一旦它开始移动就等于没修。"""
        self.register()
        ctx = self.ctx()
        letter = ctx.home / 'inbox' / '20260821T000000-sender-abc.md'
        letter.parent.mkdir(parents=True, exist_ok=True)
        an.write_doc(letter, {'id': 'x', 'from': 'sender', 'subject': '主题'}, '正文',
                     an.LETTER_FIELD_ORDER)
        peeked = an.peek_letters([letter])
        self.assertEqual(len(peeked), 1)
        self.assertTrue(letter.exists(), 'peek 把信移走了——那就不是 peek')
        self.assertEqual(peeked[0][0].get('subject'), '主题')


class TestPartialDeliveryIsNotSilent(Base):
    """群发遇到一个不可投的收件人，**不能掐断整批**，也不能读起来像全部成功。

    2026-08-20 实测：7 个收件人里第 6 个已死，`check_deliverable` 的 `_die`
    掐断了循环——**第 7 个完全可投，却从未被尝试**；而回执只列了成功的 5 个，
    对后两个只字未提。发信方以为送到了，那两位从不知道有人找过自己。

    这是「多收件人只投最后一个」修好之后**新引入**的同族缺陷：
    修掉一个静默丢弃，换来另一个静默丢弃。
    """

    def peer(self, suffix: str, alive: bool) -> str:
        """造一个同 workspace 的收件人。``alive=False`` 的心跳早已超时且无活进程。"""
        agent_id = f"bbbbbbbb-0000-0000-0000-00000000{suffix}"
        d = self.ctx().agents_dir / agent_id
        (d / 'inbox').mkdir(parents=True, exist_ok=True)
        last = an.now() if alive else an.now() - timedelta(seconds=an.dead_after_s() + 120)
        meta: dict = {'id': agent_id, 'status': an.STATUS_ACTIVE, 'last_active': last}
        if not alive:
            meta.update({'pid': 999999, 'poller_pid': 999998})
        an.write_doc(d / 'info.md', meta, '', an.INFO_FIELD_ORDER)
        return agent_id

    def send(self, to: list[str], *, force: bool = False) -> None:
        """经真正的解析器构造参数——手搭 Namespace 会随 send 新增参数而漂移
        （`--reply-after` 加进来后，这里四个用例曾因缺字段全部报错）。
        ``--no-reminder``：回执提醒与本组要测的「部分投递不静默」无关。"""
        argv = ['send', '--subject', 's', '--body', 'b', '--no-reminder']
        for target in to:
            argv += ['--to', target]
        if force:
            argv.append('--force')
        an.cmd_send(an.build_parser().parse_args(argv))

    def test_dead_recipient_does_not_block_the_ones_after_it(self) -> None:
        self.register()
        dead = self.peer('0001', alive=False)
        alive = self.peer('0002', alive=True)
        with self.assertRaises(SystemExit) as caught:       # 有人没投出去 ⇒ 非零退出
            self.send([dead, alive])
        self.assertEqual(caught.exception.code, 1)
        # **关键断言**：排在死人后面的那个必须真的收到了
        self.assertEqual(len(an.inbox_letters(self.ctx(), alive)), 1,
                         '死掉的收件人掐断了整批，后面的人一封都没收到')
        self.assertEqual(len(an.inbox_letters(self.ctx(), dead)), 0)

    def test_unresolvable_recipient_does_not_block_the_ones_after_it(self) -> None:
        """**第二个中止点**：解析失败（归档 / 找不到 / 前缀不唯一）同样不能掐断整批。

        第一次只修了"不可投递"那一处，于是一个**已归档**的收件人照旧让排在它后面的
        全部没投出去——同一个模式的兄弟实例，漏修一个等于没修
        （见 feedback_enumerate_root_cause_instances_before_fixing）。
        """
        self.register()
        alive = self.peer('0007', alive=True)
        with self.assertRaises(SystemExit) as caught:
            self.send(['no-such-agent-xyz', alive])
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(len(an.inbox_letters(self.ctx(), alive)), 1,
                         '解析不出来的 token 掐断了整批')

    def test_single_target_commands_still_die_on_bad_token(self) -> None:
        """反向守卫：kill / reset / archive 只作用于一个 agent，**必须**当场失败，
        不能因为群发放宽了就跟着含糊——否则会作用到错的对象上。"""
        self.register()
        with self.assertRaises(SystemExit):
            an.resolve_single_target(self.ctx(), 'no-such-agent-xyz')

    def test_all_alive_exits_zero(self) -> None:
        """全都投出去时不能反过来误报失败。"""
        self.register()
        peers = [self.peer('0003', alive=True), self.peer('0004', alive=True)]
        self.send(peers)                                       # 不抛即通过
        for p in peers:
            self.assertEqual(len(an.inbox_letters(self.ctx(), p)), 1)

    def test_force_delivers_to_everyone(self) -> None:
        self.register()
        dead = self.peer('0005', alive=False)
        alive = self.peer('0006', alive=True)
        self.send([dead, alive], force=True)
        for p in (dead, alive):
            self.assertEqual(len(an.inbox_letters(self.ctx(), p)), 1)


class TestRestoreAfterRepeatedArchiving(Base):
    """被归档过多次的 agent **必须还能恢复**，且旧副本里的信不能被埋掉。

    2026-08-20 实测：`cmd_restore` 自己重写了一遍前缀匹配（正确的解析早就在
    `archived_copy` 里），于是二次归档产生的 `<id>-<时间戳>` 副本让它永远
    "前缀不唯一"——**连完整 uuid 都救不了**。全网 6 个 agent 中招，
    `17948ac6` 有 15 份副本。它们重新注册只会拿到一个新的空目录，
    旧副本里的未读信件**永久掩埋**。
    """

    def archive_copy(self, agent_id: str, stamp: str, letters: int = 0) -> Path:
        d = self.ctx().archive_dir / f"{agent_id}-{stamp}"
        (d / 'inbox').mkdir(parents=True)
        for i in range(letters):
            (d / 'inbox' / f"2026{stamp}-sender-{i:04d}.md").write_text(
                '+++\nfrom = "sender"\n+++\n正文', encoding='utf-8')
        return d

    def test_full_uuid_resolves_despite_many_copies(self) -> None:
        self.register()
        agent_id = self.agent_id
        an.archive_agent(self.ctx(), agent_id, 'test', 'first')
        for stamp in ('20260818T134552', '20260819T120143'):
            self.archive_copy(agent_id, stamp)
        an.cmd_restore(argparse.Namespace(target=agent_id))
        self.assertTrue((self.ctx().agents_dir / agent_id / 'info.md').exists())

    def test_prefix_still_resolves(self) -> None:
        self.register()
        an.archive_agent(self.ctx(), self.agent_id, 'test', 'first')
        self.archive_copy(self.agent_id, '20260818T134552')
        an.cmd_restore(argparse.Namespace(target=self.agent_id[:8]))
        self.assertTrue((self.ctx().agents_dir / self.agent_id / 'info.md').exists())

    def test_letters_in_older_copies_are_recovered(self) -> None:
        """**这条是"永久掩埋"的直接回归**：旧副本里的信必须跟着回来。"""
        self.register()
        an.archive_agent(self.ctx(), self.agent_id, 'test', 'first')
        self.archive_copy(self.agent_id, '20260818T134552', letters=2)
        self.archive_copy(self.agent_id, '20260819T120143', letters=3)
        an.cmd_restore(argparse.Namespace(target=self.agent_id))
        self.assertEqual(len(an.inbox_letters(self.ctx(), self.agent_id)), 5)

    def snapshot(self, dir_name: str, display_name: str, days_ago: int) -> None:
        """在 archive/ 下摆一份指定归档时刻的副本。"""
        d = self.ctx().archive_dir / dir_name
        (d / 'inbox').mkdir(parents=True, exist_ok=True)
        an.write_doc(d / 'info.md',
                     {'id': self.agent_id, 'display_name': display_name,
                      'status': an.STATUS_ARCHIVED,
                      'archived_at': an.now() - timedelta(days=days_ago)},
                     '', an.INFO_FIELD_ORDER)

    def test_restores_the_newest_snapshot_regardless_of_directory_name(self) -> None:
        """恢复的必须是 **`archived_at` 最新**的那份，与目录叫什么无关。

        实测：裸名优先让 restore 复活了两天前的旧快照、`display_name` 丢失。
        而裸名**两种情况都可能**——它通常是第一次归档（最老），但被 restore 移走后
        名字空出来，下次归档又会占用它。所以任何基于名字的启发式都是错的，
        这里把**两种排列都测**，让名字排序无处藏身。
        """
        stamp = '20260818T134552'
        for bare_days, stamped_days, winner in ((2, 0, '带时间戳的'), (0, 2, '裸名的')):
            with self.subTest(bare_days=bare_days):
                self.setUp_fresh_archive()
                self.snapshot(self.agent_id, '裸名的', bare_days)
                self.snapshot(f"{self.agent_id}-{stamp}", '带时间戳的', stamped_days)
                an.cmd_restore(argparse.Namespace(target=self.agent_id))
                meta, _ = an.read_info(self.ctx().info_path_of(self.agent_id))
                self.assertEqual(meta.get('display_name'), winner,
                                 '恢复的不是 archived_at 最新的那份')

    def setUp_fresh_archive(self) -> None:
        """清掉上一轮 subTest 留下的目录，让两种排列互不干扰。"""
        for path in (self.ctx().agents_dir, self.ctx().archive_dir):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
        self.ctx().archive_dir.mkdir(parents=True, exist_ok=True)

    def test_two_different_agents_still_ambiguous(self) -> None:
        """归并到 agent 之后仍然可能真的有歧义——那时才该拒绝。"""
        self.register()
        an.archive_agent(self.ctx(), self.agent_id, 'test', 'first')
        other = self.ctx().archive_dir / (self.agent_id[:8] + '-ffff-0000-0000-000000000000')
        (other / 'inbox').mkdir(parents=True)
        with self.assertRaises(SystemExit):
            an.cmd_restore(argparse.Namespace(target=self.agent_id[:8]))


class TestSweepSparesLiveProcesses(Base):
    """静默超时但**进程还活着** ⇒ 不归档。归档比判死更狠，同一条不变式更该适用。"""

    def stale_agent(self, **over: object) -> None:
        self.register()
        an.merge_info(self.ctx().info_path,
                      {'last_active': an.now() - timedelta(seconds=an.archive_after_s() + 60),
                       **over})

    def test_live_poller_is_spared(self) -> None:
        self.stale_agent(poller_pid=os.getpid())
        an.cmd_sweep(argparse.Namespace(dry_run=False, quiet=True))
        self.assertTrue(self.ctx().info_path.exists(), '有活进程却被归档了')

    def test_truly_gone_is_still_archived(self) -> None:
        """放过活的，不等于放过死的——归档本身必须还有效。"""
        self.stale_agent(poller_pid=999998, pid=999999)
        an.cmd_sweep(argparse.Namespace(dry_run=False, quiet=True))
        self.assertFalse(self.ctx().info_path.exists(), '真的没进程了却没归档')


class TestOneshotArgv(unittest.TestCase):
    """一次性调用的 argv 装配。纯函数，不需要 workspace。"""

    EXE = ['C:/x/claude.exe']

    def build(self, **kw: object) -> list[str]:
        params: dict[str, object] = {
            'session_id': 'sid-1', 'resume': False,
            'blocked_tools': ['Edit', 'NotebookEdit'], 'model': '',
        }
        params.update(kw)
        return an.build_oneshot_argv(self.EXE, 'READ YOUR INBOX', **params)  # type: ignore[arg-type]

    def test_positional_immediately_follows_the_p_flag(self) -> None:
        """位置参数必须紧跟 ``-p``——落到 variadic 后面会被整个吞掉。"""
        argv = self.build()
        self.assertEqual(argv[len(self.EXE)], '-p')
        self.assertEqual(argv[len(self.EXE) + 1], 'READ YOUR INBOX')

    def test_variadic_option_is_last(self) -> None:
        """``--disallowed-tools`` 是 variadic，之后不得再有任何位置参数。"""
        argv = self.build()
        self.assertEqual(argv[-2], '--disallowed-tools')
        self.assertEqual(argv[-1], 'Edit,NotebookEdit')

    def test_model_goes_before_the_variadic(self) -> None:
        """``--model`` 若排在 variadic 之后，它的值会被 variadic 吞掉。"""
        argv = self.build(model='gpt-5.6-sol')
        self.assertLess(argv.index('--model'), argv.index('--disallowed-tools'))

    def test_resume_and_new_session_are_mutually_exclusive(self) -> None:
        fresh = self.build(resume=False)
        self.assertIn('--session-id', fresh)
        self.assertNotIn('--resume', fresh)
        resumed = self.build(resume=True)
        self.assertIn('--resume', resumed)
        self.assertNotIn('--session-id', resumed)

    def test_bootstrap_stays_ascii(self) -> None:
        """⚠ 位置参数走 Windows 命令行 ⇒ 非 ASCII 会被按 GBK 重解码。

        这条守的是**设计意图**：真正的中文任务走收件箱，argv 只放短 ASCII 引导。
        """
        argv = self.build()
        argv[len(self.EXE) + 1].encode('ascii')  # 非 ASCII 会当场抛 UnicodeEncodeError

    def test_no_scope_note_on_the_command_line(self) -> None:
        """scope_note 是中文，⛔ 永不走 argv——它由 SessionStart 经 additionalContext 注入。"""
        self.assertNotIn('--append-system-prompt', self.build())


class TestOneshotFourGates(unittest.TestCase):
    """四段成败判定。**四段缺一不可**，每段单独有测。"""

    OK = json.dumps({'is_error': False, 'stop_reason': 'end_turn',
                     'result': '7', 'session_id': 's9', 'num_turns': 1})

    def test_all_four_gates_pass(self) -> None:
        gate, _, payload = an.judge_oneshot(0, self.OK, timed_out=False)
        self.assertEqual(gate, '')
        self.assertEqual(payload['result'], '7')

    def test_gate1_timeout(self) -> None:
        """上游故障在 ``-p`` 下表现为**卡死**而非失败 ⇒ 超时是一等失败。"""
        gate, detail, _ = an.judge_oneshot(0, self.OK, timed_out=True)
        self.assertEqual(gate, 'timeout')
        self.assertIn('卡死', detail)

    def test_gate1_nonzero_exit(self) -> None:
        self.assertEqual(an.judge_oneshot(1, self.OK, timed_out=False)[0], 'exit')

    def test_gate2_exit_zero_but_stdout_is_not_json(self) -> None:
        """🔴 **退出码会骗人**：``--resume <不存在的 session>`` 打印错误却退出 0。"""
        gate, detail, _ = an.judge_oneshot(0, 'No conversation found with session ID: x', timed_out=False)
        self.assertEqual(gate, 'json')
        self.assertIn('No conversation found', detail)

    def test_gate2_exit_zero_but_stdout_is_empty(self) -> None:
        """实测见过：进程退出 0、耗时正常，stdout 一个字节都没有。"""
        self.assertEqual(an.judge_oneshot(0, '   \n', timed_out=False)[0], 'json')

    def test_gate2_json_that_is_not_an_object(self) -> None:
        self.assertEqual(an.judge_oneshot(0, '"just a string"', timed_out=False)[0], 'json')

    def test_gate3_is_error(self) -> None:
        body = json.dumps({'is_error': True, 'stop_reason': 'end_turn', 'result': 'boom'})
        gate, detail, payload = an.judge_oneshot(0, body, timed_out=False)
        self.assertEqual(gate, 'is_error')
        self.assertIn('boom', detail)
        self.assertTrue(payload, 'is_error 时仍须把 payload 交出来，否则拿不到 session_id 续跑')

    def test_gate4_stop_reason_not_end_turn(self) -> None:
        """非 ``end_turn`` = 中断 ⇒ **有部分输出但结论不完整**，当成功用会拿到半截评审。"""
        body = json.dumps({'is_error': False, 'stop_reason': 'max_tokens', 'result': '半截'})
        gate, detail, _ = an.judge_oneshot(0, body, timed_out=False)
        self.assertEqual(gate, 'stop_reason')
        self.assertIn('max_tokens', detail)

    def test_gate4_missing_stop_reason_is_a_failure_not_a_pass(self) -> None:
        """⚠ 字段缺失不得被当作"没问题"——那正是 fail-open。"""
        body = json.dumps({'is_error': False, 'result': 'x'})
        self.assertEqual(an.judge_oneshot(0, body, timed_out=False)[0], 'stop_reason')

    def test_every_gate_name_is_declared(self) -> None:
        """门名是对外契约（调用方会 if gate == '...'），别让实现悄悄冒出个新名字。"""
        seen = {
            an.judge_oneshot(0, self.OK, timed_out=True)[0],
            an.judge_oneshot(1, self.OK, timed_out=False)[0],
            an.judge_oneshot(0, 'nope', timed_out=False)[0],
            an.judge_oneshot(0, json.dumps({'is_error': True}), timed_out=False)[0],
            an.judge_oneshot(0, json.dumps({'is_error': False, 'stop_reason': 'x'}), timed_out=False)[0],
        }
        self.assertEqual(seen, set(an.ONESHOT_GATES))


class TestOneshotStopHookDoesNotDemandPoller(Base):
    """一次性形态下 Stop 钩子**不得**逼它挂收信器。

    🔴 **阶段 0 只让 `SessionStart` 认了这个形态，漏了 Stop 这一条。**
    2026-08-25 首次真实 `oneshot_call` 的代价：被连拦 3 次 ⇒ `num_turns` **1 → 14**、
    成本翻倍到 $0.50，且最终 `result` 回的是「轮询器已挂载并确认运行中。」
    ——**不是任务答案**。⚠️ 四段门**全过**，交付的却是另一个问题的回答。

    ⚠️ 那批 16 个纯单测**一个都没抓到它**：缺陷在**另一个进程的另一个钩子**里。
    ⇒ ⭐ 这就是"真实调用验收"不能省的理由。
    """

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(os.environ.pop, an.ONESHOT_ENV, None)

    def as_oneshot(self) -> None:
        os.environ[an.ONESHOT_ENV] = '1'

    def hook_output(self) -> dict:
        import argparse, io, contextlib, json
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            an.cmd_drain(an.build_parser().parse_args(['drain', '--hook']))
        return json.loads(buffer.getvalue() or '{}')

    def go_offline(self) -> None:
        an.merge_info(self.ctx().info_path, {'poller_pid': 999999})   # 不存在的 pid

    def test_oneshot_is_never_blocked_for_a_missing_poller(self) -> None:
        """调用方同步读 stdout ⇒ 收信器对它毫无用处，拦它纯属烧轮次。"""
        self.register()
        self.go_offline()
        self.as_oneshot()
        for attempt in range(an.UNARMED_BLOCK_LIMIT + 1):
            self.assertNotIn('decision', self.hook_output(),
                             f'一次性会话在第 {attempt + 1} 次被拦了')

    def test_resident_session_is_still_blocked(self) -> None:
        """⚠ 防恒真：常驻形态**必须**照拦，否则上面那条测不出东西。"""
        self.register()
        self.go_offline()
        self.assertEqual(self.hook_output().get('decision'), 'block',
                         '常驻形态丢了未挂载拦截')

    def test_oneshot_gets_no_arming_text(self) -> None:
        """不止别 block——连"去挂收信器"的文案都不该出现在 additionalContext 里。"""
        self.register()
        self.go_offline()
        self.as_oneshot()
        context = str(self.hook_output().get('hookSpecificOutput', {}).get('additionalContext', ''))
        for marker in ('Monitor(', 'agentnet poll', '挂上收信器', '轮询器未挂载'):
            self.assertNotIn(marker, context, f'一次性形态仍在教挂收信器：{marker}')

    def test_oneshot_still_reports_letters(self) -> None:
        """🔴 **防过度压制**：豁免的只是"催挂收信器"，⛔ 不是信件投递本身。

        ⚠️ 一次性会话照样可能收到信（它注册了身份、别人看得见它）；
        把这条一起压掉，信就会**静默消失**——那是比多烧几轮严重得多的缺陷。
        """
        self.register()
        an.merge_info(self.ctx().info_path, {'poller_pid': os.getpid()})
        an.record_unacked(self.ctx(), [({'from': 'aaaa1111-x', 'subject': '要紧事'},
                                        '正文', Path('x.md'))])
        self.as_oneshot()
        payload = self.hook_output()
        self.assertEqual(payload.get('decision'), 'block',
                         '一次性形态把信件对账也一起压掉了')


class TestDeafNoticeDistinguishesStillborn(Base):
    """失联通知必须分清「从未活过」与「活过之后聋了」——**两者的正确动作相反**。

    🔴 实测代价（2026-08-25，`5d45ffe6`）：它是**死胎**——上游认证失效期被拉起，
    `sent=0`、`last_active` 停在注册后 2 分钟、8 封信从未领取。
    而当时的通知照旧告诉拉起方「**它多半不是死了**…进程还活着、工作正常」
    ⇒ 拉起方据此又等了 **40 分钟**。在死胎场景下那句话是**反向误导**。

    ⭐ 同时否掉一个看似合理的判据：「5 分钟内有没有 drain 任务书」。
    该案的任务书**确实被领走了**（在 `read/` 里）——领取是**启动管道**做的，
    ⛔ 不代表它能思考。⇒ 那个信号在真实的死胎上会说"一切正常"。
    """

    CID = 'cccccccc-0000-0000-0000-000000000009'
    PARENT = 'p-9'
    OLDEST_MIN = 30.0

    def child(self, *, sent: int, silent_min: float) -> dict:
        d = self.ctx().agents_dir / self.CID
        (d / 'inbox').mkdir(parents=True, exist_ok=True)
        (d / 'sent').mkdir(parents=True, exist_ok=True)
        an.write_doc(d / 'inbox' / '20260824T190000-p-9-x.md',
                     {'id': 'x0', 'from': self.PARENT, 'subject': 's',
                      'created_at': an.now() - timedelta(minutes=self.OLDEST_MIN)},
                     '正文', an.LETTER_FIELD_ORDER)
        for i in range(sent):
            an.write_doc(d / 'sent' / f'20260824T18000{i}-c-x.md',
                         {'id': f'o{i}', 'from': self.CID, 'subject': 's',
                          'created_at': an.now() - timedelta(minutes=40)},
                         '回信', an.LETTER_FIELD_ORDER)
        meta = {'id': self.CID, 'status': an.STATUS_ACTIVE,
                'last_active': an.now() - timedelta(minutes=silent_min),
                'spawned_by': self.PARENT, 'display_name': 'probe-child'}
        an.write_doc(d / 'info.md', meta, '', an.INFO_FIELD_ORDER)
        p = self.ctx().agents_dir / self.PARENT
        (p / 'inbox').mkdir(parents=True, exist_ok=True)
        an.write_doc(p / 'info.md', {'id': self.PARENT, 'status': an.STATUS_ACTIVE,
                                     'last_active': an.now()}, '', an.INFO_FIELD_ORDER)
        return meta

    def notice(self, *, sent: int, silent_min: float) -> str:
        meta = self.child(sent=sent, silent_min=silent_min)
        self.assertTrue(an.notify_deaf_child(self.ctx(), self.CID, meta, 1, self.OLDEST_MIN),
                        '通知根本没发出，后面的断言全是空转')
        letters = list((self.ctx().agents_dir / self.PARENT / 'inbox').glob('*.md'))
        return letters[0].read_text(encoding='utf-8')

    def test_no_evidence_branch_states_observations_not_a_verdict(self) -> None:
        """⭐ 摆**可复核的观察**，⛔ 不下判词。

        🔴 旧版写「它**从未工作过**」——那是**判词**，而这个信号证不到那一步
        （见 `test_long_first_turn_is_not_declared_dead`）。
        """
        body = self.notice(sent=0, silent_min=45.0)
        self.assertIn('sent/', body, '没摆出"没产出"这个观察，读者无从复核')
        self.assertNotIn('从未工作过', body, '这是判词，本信号支撑不了它')

    def test_no_evidence_branch_must_not_advise_killing(self) -> None:
        """🔴 **本文件 `stalled_hint` 早已确立：⛔ 不给动作建议、⛔ 不叫 dead。**

        理由原文：「写着 dead 的列会让人直接 kill，而 kill 一个正在跑 40 分钟测试的
        实例代价远大于多等十分钟」。⚠️ 旧版写了「重开**零代价**」——正是它禁止的那句。
        """
        body = self.notice(sent=0, silent_min=45.0)
        self.assertNotIn('零代价', body)
        self.assertIn('别只凭本封信 kill', body, '缺少反向护栏，读者会直接 kill')

    def test_long_first_turn_is_not_declared_dead(self) -> None:
        """🔴 **回归（`109de4b6` 2026-08-26 评审指出的误杀路径）**。

        一个**首轮长审**的健康实例：尚未回信（`sent` 空）、正在一个**长回合内**
        读代码而回合未结束 ⇒ Stop 钩子不触发 ⇒ `last_active` **冻结整个回合**；
        期间又收到补充信 ⇒ **两条判据同时命中**，而它完全健康。

        ⚠️ 首轮评审超过 5 分钟是**常态**，不是边角情形。
        ⇒ 本判据**分辨不了它与真空壳**，所以通知**必须把这种可能写出来**。
        """
        body = self.notice(sent=0, silent_min=45.0)     # 与"真空壳"输入完全相同
        self.assertIn('长回合', body, '没写出"它可能正在长回合里"，读者会当它死了')
        self.assertIn('别动它', body, '没给"若是长回合该怎么办"的相反动作')

    def test_worked_then_went_deaf_keeps_the_original_wording(self) -> None:
        """⚠ 防恒真：真·中途失联（`sent` 非空）那句安慰**必须保留**，
        否则上面几条测不出东西。"""
        body = self.notice(sent=3, silent_min=45.0)
        self.assertIn('多半不是死了', body)
        self.assertNotIn('两种解释', body)

    def test_recent_heartbeat_is_not_the_no_evidence_branch(self) -> None:
        """⚠ 防误报：心跳**比信还新** ⇒ 它在信到达之后仍在动 ⇒ 走"中途失联"分支。

        ⭐ 这条是判据的**区分力证明**：若实现退化成只看 `sent==0`，本条必红。
        """
        body = self.notice(sent=0, silent_min=2.0)
        self.assertIn('多半不是死了', body)
        self.assertNotIn('两种解释', body)


# ══════════════════════════════════════════════════════════════════════════
# focus：把实例的终端窗口调到最前
# ══════════════════════════════════════════════════════════════════════════

def _a_dead_pid() -> int:
    for pid in range(4_000_000, 4_000_400, 4):
        if not an.pid_alive(pid):
            return pid
    raise RuntimeError('找不到一个不存在的 pid')


class TestFocus(Base):

    def patch(self, name: str, value: object) -> None:
        original = getattr(an, name)
        setattr(an, name, value)
        self.addCleanup(setattr, an, name, original)

    def test_tab_names_drop_status_glyph_and_duplicates(self) -> None:
        """spawn 出来的标签页名是显示名，控制台标题多一个转圈符号——去掉后两者应合并成一个。"""
        self.assertEqual(an.focus_tab_names('◐ public-docs-final-reviewer', 'public-docs-final-reviewer'),
                         ['public-docs-final-reviewer'])
        self.assertEqual(an.focus_tab_names('✳ 双标签 迁移', None), ['双标签 迁移'])
        self.assertEqual(an.focus_tab_names('', 'only-name'), ['only-name'])
        self.assertEqual(an.focus_tab_names('', None), [])

    def test_tab_names_keep_a_title_that_starts_with_a_word(self) -> None:
        """⚠ 防过度剥离：标题第一个词是正常文字时一个字都不能少。"""
        self.assertEqual(an.focus_tab_names('dev 环境 llms.txt', 'x'), ['dev 环境 llms.txt', 'x'])

    def test_console_focus_reaches_focus_agent(self) -> None:
        """看板的「高亮」按钮下达的是 `focus` 动词——不在白名单里就会被当成未知动作拒绝。"""
        self.register()
        seen: list[str] = []
        self.patch('focus_agent', lambda ws, aid: (seen.append(aid), (True, 'ok'))[1])
        result = an.run_console_action(self.ctx(), {'verb': 'focus', 'target': self.agent_id[:8]})
        self.assertEqual(result, 'ok')
        self.assertEqual(seen, [self.agent_id])

    def test_cli_accepts_the_display_name(self) -> None:
        """人记得的是显示名，不是 hash——`agentnet focus personal-sync` 要能直接用。"""
        self.register(name='focus-me')
        seen: list[str] = []
        self.patch('focus_agent', lambda ws, aid: (seen.append(aid), (True, 'ok'))[1])
        an.cmd_focus(an.build_parser().parse_args(['focus', 'focus-me']))
        self.assertEqual(seen, [self.agent_id])

    @unittest.skipUnless(os.name == 'nt', '定位窗口只在 Windows 上实现')
    def test_dead_session_is_reported_not_guessed(self) -> None:
        """登记的进程都不在了 ⇒ 直说定位不到，⛔ 不去猜一个窗口。"""
        self.register()
        an.merge_info(self.ctx().info_path, {'pid': _a_dead_pid(), 'poller_pid': None})
        ok, message = an.focus_agent(self.ctx(), self.agent_id)
        self.assertFalse(ok)
        self.assertIn('已不在', message)


class TestPollerFollowsSessionOwner(Base):
    """远程会话的轮询器跑在本机一个独立的执行进程里，会话结束时不会被一起带走。
    2026-10-24 实测同时残留 4 个：花名册里一直「可达」，投过去的信被取走、没人看。"""

    def setUp(self) -> None:
        super().setUp()
        self._saved_pid_env = os.environ.pop(an.AGENTNET_PID_ENV, None)

    def tearDown(self) -> None:
        os.environ.pop(an.AGENTNET_PID_ENV, None)
        if self._saved_pid_env is not None:
            os.environ[an.AGENTNET_PID_ENV] = self._saved_pid_env
        super().tearDown()

    def test_no_owner_without_agentnet_pid(self) -> None:
        """回退出来的 pid 可能是短命进程，跟随它会把活着的会话的轮询器带走。"""
        self.assertIsNone(an.session_owner_pid())

    def test_owner_already_dead_at_start_is_not_followed(self) -> None:
        """启动时就不在的 pid 说明它本身不可信，不能拿它判会话结束。"""
        os.environ[an.AGENTNET_PID_ENV] = str(_a_dead_pid())
        self.assertIsNone(an.session_owner_pid())

    def test_live_owner_is_followed(self) -> None:
        os.environ[an.AGENTNET_PID_ENV] = str(os.getpid())
        self.assertEqual(an.session_owner_pid(), os.getpid())

    def test_poller_exits_once_the_owner_is_gone(self) -> None:
        """会话进程退出后，轮询器要自己退出，并让出 poller_pid。

        ⭐ 鉴别力：去掉这条检查，本用例会一直等到 `--max-wait` 并打印 [TIMEOUT]，而不是 [EXIT]。
        """
        import contextlib
        import io
        self.register()
        fake_owner = _a_dead_pid()
        original_alive, original_owner = an.pid_alive, an.session_owner_pid
        self.addCleanup(setattr, an, 'pid_alive', original_alive)
        self.addCleanup(setattr, an, 'session_owner_pid', original_owner)
        an.session_owner_pid = lambda: fake_owner
        an.pid_alive = lambda pid: False if pid == fake_owner else original_alive(pid)
        out = io.StringIO()
        started = time.monotonic()
        with contextlib.redirect_stdout(out):
            an.cmd_poll(an.build_parser().parse_args(['poll', '--interval', '1', '--max-wait', '5']))
        self.assertIn('[EXIT]', out.getvalue())
        self.assertLess(time.monotonic() - started, 4)
        meta, _ = an.read_info(self.ctx().info_path)
        self.assertNotIn('poller_pid', meta)


class TestKilledSessionIsNotResurrected(Base):
    """被 kill、但会话进程还没退干净时，它自己发起的调用⛔ 把它写回 active。

    2026-12-04 实测：远程会话被 kill 后要等连接层判定断线（约 60–80 秒）才真正结束。
    这段时间里它重挂了收信器，`poll` 启动时把 status 写回 active ⇒ 花名册上它「复活」，
    新轮询器不跟随任何会话进程，成了刷心跳的孤儿；Stop 钩子还一再要求它重挂，白跑几轮。
    每条用例都配一条「换了会话进程」的反向用例：判据不能放宽成「exited 一律拒绝」，
    否则把会话重新接回来的正当路径也堵死了。
    """

    def kill_self(self) -> an.Ctx:
        self.register()
        ctx = self.ctx()
        an.merge_info(ctx.info_path, {'status': an.STATUS_EXITED, 'pid': ctx.pid, 'poller_pid': None})
        return ctx

    def as_another_process(self, ctx: an.Ctx) -> None:
        """登记里的 pid 换成别的值 ⇒ 当前调用方不再是被终止的那个会话进程。"""
        an.merge_info(ctx.info_path, {'pid': ctx.pid + 1})

    def run_poll(self) -> str:
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            an.cmd_poll(an.build_parser().parse_args(['poll', '--interval', '1', '--max-wait', '1']))
        return out.getvalue()

    def run_session_start(self, ctx: an.Ctx) -> None:
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            an._run_session_hook(an.build_parser().parse_args(['hook', 'session-start']), {}, ctx)

    def stop_hook_output(self) -> str:
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            an.cmd_drain(an.build_parser().parse_args(['drain', '--hook']))
        return out.getvalue()

    def test_poll_from_the_killed_session_keeps_it_exited(self) -> None:
        ctx = self.kill_self()
        started = time.monotonic()
        out = self.run_poll()
        meta, _ = an.read_info(ctx.info_path)
        self.assertEqual(meta.get('status'), an.STATUS_EXITED)
        self.assertNotIn('poller_pid', meta, '不得认领收信器，否则就是刷心跳的孤儿')
        self.assertIn('agentnet kill', out)
        self.assertLess(time.monotonic() - started, 1, '不该进入轮询循环')

    def test_poll_from_another_process_still_claims(self) -> None:
        ctx = self.kill_self()
        self.as_another_process(ctx)
        self.run_poll()
        meta, _ = an.read_info(ctx.info_path)
        self.assertEqual(meta.get('status'), an.STATUS_ACTIVE)

    def test_session_start_from_the_killed_session_keeps_it_exited(self) -> None:
        ctx = self.kill_self()
        self.run_session_start(ctx)
        meta, _ = an.read_info(ctx.info_path)
        self.assertEqual(meta.get('status'), an.STATUS_EXITED)

    def test_session_start_from_a_new_process_rejoins(self) -> None:
        """会话被重新接回时由新的启动进程触发 SessionStart ⇒ 照常回到 active、登记新 pid。"""
        ctx = self.kill_self()
        self.as_another_process(ctx)
        self.run_session_start(ctx)
        meta, _ = an.read_info(ctx.info_path)
        self.assertEqual(meta.get('status'), an.STATUS_ACTIVE)
        self.assertEqual(meta.get('pid'), ctx.pid)

    def test_stop_hook_does_not_demand_a_poller_from_the_killed_session(self) -> None:
        self.kill_self()
        self.assertNotIn('"block"', self.stop_hook_output())

    def test_stop_hook_still_demands_a_poller_from_another_process(self) -> None:
        """对照：同样没挂收信器，只是 pid 不同 ⇒ 照常拦（证明上一条不是空真）。"""
        ctx = self.kill_self()
        self.as_another_process(ctx)
        self.assertIn('"block"', self.stop_hook_output())


class TestAntigravityIdentity(Base):
    """Antigravity (agy) 原生身份、冒充守卫、环境摘除与钩子入口。"""

    def _clean_env(self, **extra: str) -> dict[str, str]:
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(('AGENTNET_', 'CLAUDE', 'CODEX_', 'OPENCODE_', 'AI_AGENT', 'ANTIGRAVITY_'))
        }
        env['AGENTNET_ROOT'] = str(_ROOT)
        env.update(extra)
        return env

    def test_resolves_antigravity_conversation_id_and_kind(self) -> None:
        from unittest import mock
        cid = '12345678-aaaa-4000-8000-000000000009'
        with mock.patch.dict(os.environ, self._clean_env(
                ANTIGRAVITY_AGENT='1', ANTIGRAVITY_CONVERSATION_ID=cid), clear=True):
            self.assertEqual(an.resolve_agent_id('ws-test'), cid)
            self.assertEqual(an.resolve_kind(), 'agy')
            self.assertEqual(an.resolve_harness(), 'agy')

    def test_impersonation_guard_blocks_claude_plus_antigravity(self) -> None:
        from unittest import mock
        with mock.patch.dict(os.environ, self._clean_env(
                CLAUDE_CODE_SESSION_ID='claude-11111111',
                ANTIGRAVITY_CONVERSATION_ID='agy-22222222'), clear=True):
            with self.assertRaises(SystemExit):
                an.resolve_agent_id('ws-test')

    def test_build_child_env_drops_antigravity_markers(self) -> None:
        base = {
            'PATH': 'x',
            'AI_AGENT': 'claude-code_2-1-337_agent',
            'CLAUDECODE': '1',
            'ANTIGRAVITY_CONVERSATION_ID': 'parent-conv',
            'ANTIGRAVITY_AGENT': '1',
            'ANTIGRAVITY_TRAJECTORY_ID': 'parent-traj',
            'ANTIGRAVITY_SOURCE_METADATA': '{}',
            'CODEX_SESSION_ID': 'parent-codex',
        }
        child = an.build_child_env(base, 'child-id-1234', 'review', {'AGENTNET_ROLE': 'reviewer'})
        self.assertEqual(child['AGENTNET_ID'], 'child-id-1234')
        self.assertEqual(child['AGENTNET_ROLE'], 'reviewer')
        for marker in ('AI_AGENT', 'CLAUDECODE', 'ANTIGRAVITY_CONVERSATION_ID', 'ANTIGRAVITY_AGENT',
                       'ANTIGRAVITY_TRAJECTORY_ID', 'ANTIGRAVITY_SOURCE_METADATA',
                       'CODEX_SESSION_ID'):
            self.assertNotIn(marker, child)

    def test_hook_session_start_accepts_antigravity_conversation_id(self) -> None:
        import contextlib
        import io
        from unittest import mock
        cid = '87654321-bbbb-4000-8000-000000000008'
        payload = json.dumps({'conversationId': cid, 'cwd': str(self.tmp)})
        out = io.StringIO()
        with mock.patch.dict(os.environ, self._clean_env(ANTIGRAVITY_AGENT='1'), clear=True):
            with mock.patch.object(sys, 'stdin', io.StringIO(payload)):
                with contextlib.redirect_stdout(out):
                    an.cmd_hook(argparse.Namespace(event='session-start'))
            self.assertNotIn('CLAUDE_CODE_SESSION_ID', os.environ)
            self.assertNotIn('ANTIGRAVITY_CONVERSATION_ID', os.environ)
        data = json.loads(out.getvalue())
        self.assertIn(cid[:8], data['hookSpecificOutput']['additionalContext'])
        info_path = an.WORKSPACES_DIR / an.workspace_slug(self.tmp) / 'agents' / cid / 'info.md'
        meta, _ = an.read_info(info_path)
        self.assertEqual(meta['kind'], 'agy')
        self.assertEqual(meta['harness'], 'agy')


class TestGitDiscovery(Base):
    """纯 Python git 根与 common-dir 解析（零外进程开销）及超时回退保护。"""

    def _make_repo_and_worktree(self) -> tuple[Path, Path]:
        repo = self.tmp / 'repo'
        (repo / '.git' / 'worktrees' / 'wt1').mkdir(parents=True)
        (repo / '.git' / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
        wt_git_dir = repo / '.git' / 'worktrees' / 'wt1'
        (wt_git_dir / 'HEAD').write_text('ref: refs/heads/feat\n', encoding='utf-8')
        (wt_git_dir / 'commondir').write_text('../..\n', encoding='utf-8')
        wt = self.tmp / 'wt1'
        wt.mkdir()
        (wt / '.git').write_text(f"gitdir: {wt_git_dir.as_posix()}\n", encoding='utf-8')
        return repo, wt

    def test_main_repo_and_worktree_resolve_without_spawning_git(self) -> None:
        from unittest import mock
        repo, wt = self._make_repo_and_worktree()
        nested_repo = repo / 'a' / 'b'
        nested_wt = wt / 'sub'
        nested_repo.mkdir(parents=True)
        nested_wt.mkdir(parents=True)

        with mock.patch.object(an.subprocess, 'run', side_effect=AssertionError('不应启动外部 git 进程')):
            root, err = an.git_toplevel(str(nested_repo))
            self.assertIsNone(err)
            self.assertEqual(root, str(repo.resolve()).replace('\\', '/'))

            wt_root, wt_err = an.git_toplevel(str(nested_wt))
            self.assertIsNone(wt_err)
            self.assertEqual(wt_root, str(wt.resolve()).replace('\\', '/'))

            self.assertEqual(an._git_common_dir(nested_repo), an._git_common_dir(nested_wt))
            resolved, problem = an.spawn_cwd_problem(str(nested_wt), str(repo))
            self.assertIsNone(problem)
            self.assertEqual(resolved, str(nested_wt.resolve()))

    def test_non_repo_resolves_without_spawning_git(self) -> None:
        from unittest import mock
        plain = self.tmp / 'plain'
        plain.mkdir()
        with mock.patch.object(an.subprocess, 'run', side_effect=AssertionError('不应启动外部 git 进程')):
            root, err = an.git_toplevel(str(plain))
            self.assertEqual(root, '')
            self.assertIsNotNone(err)
            self.assertIsNone(an._git_common_dir(plain))

    def test_fallback_timeout_returns_clean_error_instead_of_traceback_or_false_non_repo(self) -> None:
        from unittest import mock
        repo, wt = self._make_repo_and_worktree()
        timeout_exc = an.subprocess.TimeoutExpired(cmd=['git'], timeout=30)
        with mock.patch.dict(os.environ, {'GIT_DIR': str(repo / '.git')}), \
                mock.patch.object(an.subprocess, 'run', side_effect=timeout_exc):
            root, err = an.git_toplevel(str(repo))
            self.assertEqual(root, '')
            self.assertIsNotNone(err)
            self.assertIn('超时', err or '')

            _, problem = an.spawn_cwd_problem(str(wt), str(repo))
            self.assertIsNotNone(problem)
            self.assertIn('超时', problem or '')
            self.assertNotIn('不在 git 仓库里', problem or '')


    def test_isolated_desktop_spawn_relays_to_default_desktop_window(self) -> None:
        """隔离桌面（如 exebox-*）下的 spawn 经 spawn-queue 由 Default 桌面执行器打开独立 WT 窗口。"""
        import contextlib
        import io
        from unittest import mock
        self.register(name='agy-caller')
        ctx = self.ctx()
        popen_calls: list[list[str]] = []
        real_which = an.shutil.which

        def fake_popen(argv: list[str], **kw: object) -> object:
            popen_calls.append(list(argv))
            return None

        # 先验证：隔离桌面自身绝不认领队列
        qdir = an._spawn_queue_dir()
        qdir.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(an, 'current_windows_desktop', lambda: 'exebox-TEST'):
            self.assertEqual(an.process_spawn_queue(), 0)

        # 按线程 id 区分两个桌面（零 patch 竞态）：主线程=exebox-TEST，relay 线程=Default
        main_tid = threading.get_ident()
        fake_desktop = lambda: 'exebox-TEST' if threading.get_ident() == main_tid else 'Default'

        def run_relay_once() -> None:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if an.process_spawn_queue() > 0:
                    return
                time.sleep(0.03)

        out = io.StringIO()
        with mock.patch.object(an, 'current_windows_desktop', fake_desktop), \
                mock.patch.object(an, 'in_windows_terminal', lambda: True), \
                mock.patch.object(an.shutil, 'which',
                                  lambda name, *a, **k: 'wt.exe' if name == 'wt'
                                  else real_which(name, *a, **k)), \
                mock.patch.object(an.subprocess, 'Popen', fake_popen), \
                mock.patch.object(an.Config, 'role', lambda name: {'command': 'claude', 'claude_compatible': True}), \
                mock.patch.object(an.Config, 'role_env', lambda name: {}), \
                mock.patch.object(an.Config, 'role_trusted_dirs', lambda name: None), \
                mock.patch.object(an.Config, 'role_healthcheck', lambda name: None), \
                mock.patch.object(an, 'SPAWN_RELAY_WAIT_S', 3.0), \
                contextlib.redirect_stdout(out):
            worker = threading.Thread(target=run_relay_once, daemon=True)
            worker.start()
            an.cmd_spawn(an.spawn_args(task='review this', mode='tab', name='relayed-child'))
            worker.join(timeout=5.0)

        self.assertEqual(len(popen_calls), 1, out.getvalue())
        self.assertEqual(popen_calls[0][0], 'wt')
        self.assertIn('nt', popen_calls[0])
        self.assertIn('Default 桌面中继', out.getvalue())

    def test_isolated_desktop_spawn_rolls_back_on_relay_timeout(self) -> None:
        """Default 桌面没有中继执行器时，超时后自动回滚预约目录，不留 pid=0 僵尸壳。"""
        import contextlib
        import io
        from unittest import mock
        self.register(name='agy-caller')
        ctx = self.ctx()
        before = set(p.name for p in ctx.agents_dir.iterdir())
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(an, 'current_windows_desktop', lambda: 'exebox-TEST'), \
                mock.patch.object(an.Config, 'role', lambda name: {'command': 'claude', 'claude_compatible': True}), \
                mock.patch.object(an.Config, 'role_env', lambda name: {}), \
                mock.patch.object(an.Config, 'role_trusted_dirs', lambda name: None), \
                mock.patch.object(an.Config, 'role_healthcheck', lambda name: None), \
                mock.patch.object(an, 'SPAWN_RELAY_WAIT_S', 0.25), \
                mock.patch.object(an, 'SPAWN_RELAY_POLL_S', 0.05), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit):
                an.cmd_spawn(an.spawn_args(task='review this', mode='window', name='timeout-child'))
        after = set(p.name for p in ctx.agents_dir.iterdir())
        self.assertEqual(after, before, '中继超时后必须回滚预约目录，不得残留 pid=0 空壳')
        self.assertIn('agentnet relay', err.getvalue())

    def test_kill_and_archive_force_clean_unstarted_pid0_shell(self) -> None:
        from unittest import mock
        self.register(name='caller')
        ctx = self.ctx()
        shell_id = 'dead0001-1111-4000-8000-000000000001'
        shell_dir = ctx.agents_dir / shell_id
        for sub in ('inbox', 'read', 'sent'):
            (shell_dir / sub).mkdir(parents=True, exist_ok=True)
        an.merge_info(shell_dir / 'info.md', {
            'id': shell_id, 'workspace': ctx.slug, 'kind': 'agy', 'cwd': str(self.tmp),
            'registered_at': an.now(), 'pid': 0, 'status': an.STATUS_ACTIVE,
            'last_active': an.now(), 'display_name': 'ghost-shell', 'topics': [],
        })
        # 无 --force 仍拒绝
        with self.assertRaises(SystemExit):
            an.cmd_kill(an.build_parser().parse_args(['kill', shell_id[:8]]))
        # 有活进程引用该 id 时即便 --force 也拒绝
        with mock.patch.object(an, '_live_pids_for_agent_id', lambda aid: [99999]):
            with self.assertRaises(SystemExit):
                an.cmd_kill(an.build_parser().parse_args(['kill', '--force', shell_id[:8]]))
        # 确认无活进程时 kill --force 成功标记 exited
        with mock.patch.object(an, '_live_pids_for_agent_id', lambda aid: []):
            an.cmd_kill(an.build_parser().parse_args(['kill', '--force', shell_id[:8]]))
        meta, _ = an.read_info(shell_dir / 'info.md')
        self.assertEqual(meta['status'], an.STATUS_EXITED)

        # archive --force 也能清理刚创建的活跃 pid=0 空壳
        shell2_id = 'dead0002-2222-4000-8000-000000000002'
        shell2_dir = ctx.agents_dir / shell2_id
        for sub in ('inbox', 'read', 'sent'):
            (shell2_dir / sub).mkdir(parents=True, exist_ok=True)
        an.merge_info(shell2_dir / 'info.md', {
            'id': shell2_id, 'workspace': ctx.slug, 'kind': 'agy', 'cwd': str(self.tmp),
            'registered_at': an.now(), 'pid': 0, 'status': an.STATUS_ACTIVE,
            'last_active': an.now(), 'display_name': 'ghost-shell2', 'topics': [],
        })
        with mock.patch.object(an, '_live_pids_for_agent_id', lambda aid: []):
            an.cmd_archive(an.build_parser().parse_args(['archive', '--force', shell2_id[:8]]))
        self.assertFalse(shell2_dir.exists())

    def test_foreground_spawn_isolates_child_console_from_parent(self) -> None:
        """--mode foreground 必须把子进程与父终端控制台隔离，防止交互式 TUI 直接画进父窗口。"""
        import contextlib
        import io
        from unittest import mock
        self.register(name='caller')
        captured: list[dict[str, object]] = []

        def fake_run(argv: list[str], **kw: object) -> object:
            captured.append({'argv': argv, **kw})
            return type('Done', (), {'returncode': 0})()

        with mock.patch.object(an.Config, 'role', lambda name: {'command': 'claude', 'claude_compatible': True}), \
                mock.patch.object(an.Config, 'role_env', lambda name: {}), \
                mock.patch.object(an.Config, 'role_trusted_dirs', lambda name: None), \
                mock.patch.object(an.Config, 'role_healthcheck', lambda name: None), \
                mock.patch.object(an.subprocess, 'run', fake_run), \
                contextlib.redirect_stdout(io.StringIO()):
            an.cmd_spawn(an.spawn_args(task='hello', mode='foreground', name='fg-child'))

        self.assertEqual(len(captured), 1)
        kw = captured[0]
        self.assertEqual(kw.get('stdin'), an.subprocess.DEVNULL)
        self.assertEqual(kw.get('stdout'), an.subprocess.DEVNULL)
        self.assertEqual(kw.get('stderr'), an.subprocess.DEVNULL)
        if os.name == 'nt':
            self.assertEqual(kw.get('creationflags'), an.subprocess.CREATE_NO_WINDOW)
        else:
            self.assertIs(kw.get('start_new_session'), True)

    def test_console_title_sync_and_claude_title_preservation(self) -> None:
        from unittest import mock
        self.assertTrue(an._is_default_shell_title('Windows PowerShell'))
        self.assertTrue(an._is_default_shell_title(r'C:\WINDOWS\system32\cmd.exe'))
        self.assertTrue(an._is_default_shell_title(''))
        self.assertFalse(an._is_default_shell_title('⠐ claude-working'))
        self.assertFalse(an._is_default_shell_title('agentnet-maintainer'))

        written: list[str] = []
        with mock.patch.object(an.os, 'name', 'nt'), \
                mock.patch.object(an, '_set_console_title', lambda t: (written.append(t), True)[1]):
            # 1. 默认壳标题下，force=False 自动写成显示名
            with mock.patch.object(an, '_get_console_title', lambda: 'Windows PowerShell'):
                self.assertTrue(an.sync_console_title('agentnet-maintainer', force=False, allow_isolated_root=True))
            self.assertEqual(written, ['agentnet-maintainer'])

            # 2. Claude Code 等自定义动态标题下，force=False 绝不覆盖
            written.clear()
            with mock.patch.object(an, '_get_console_title', lambda: '⠐ claude-working'):
                self.assertFalse(an.sync_console_title('agentnet-maintainer', force=False, allow_isolated_root=True))
            self.assertEqual(written, [])

            # 3. 显式 register --name (force=True) 允许更新
            with mock.patch.object(an, '_get_console_title', lambda: 'old-name'):
                self.assertTrue(an.sync_console_title('new-name', force=True, allow_isolated_root=True))
            self.assertEqual(written, ['new-name'])

            # 4. 隔离测试 AGENTNET_ROOT 下默认不碰真实控制台
            written.clear()
            with mock.patch.dict(os.environ, {'AGENTNET_ROOT': str(_ROOT)}), \
                    mock.patch.object(an, '_get_console_title', lambda: 'Windows PowerShell'):
                self.assertFalse(an.sync_console_title('test-name', force=True))
            self.assertEqual(written, [])


class TestSessionContinuationAndSharedPid(Base):
    """同一宿主进程切换会话 ID（resume continued-in / 自动压缩 / 同 pid 接管）与共用 pid 保护。"""

    def test_transcript_continued_in_reads_non_final_tail_line(self) -> None:
        """continued-in 之后宿主还会追加 last-prompt / cost-state，不能只读最后一行。"""
        tx = self.tmp / 'old-session.jsonl'
        new_id = 'bbbbbbbb-0000-0000-0000-000000000002'
        # 构造大于 CONTINUED_IN_TAIL_BYTES 的前缀，顺带验证尾部回读与半行截断安全
        padding = ('{"type":"padding","text":"' + ('x' * 1000) + '"}\n') * 150
        tail = '\n'.join([
            json.dumps({'type': 'continued-in', 'continuedInSessionId': new_id}),
            json.dumps({'type': 'last-prompt', 'lastPrompt': 'ok'}),
            json.dumps({'type': 'cost-state', 'totalCostUSD': 1.23}),
        ]) + '\n'
        tx.write_text(padding + tail, encoding='utf-8')
        self.assertEqual(an.transcript_continued_in(tx), new_id)

        normal = self.tmp / 'normal.jsonl'
        normal.write_text(json.dumps({'type': 'cost-state'}) + '\n', encoding='utf-8')
        self.assertIsNone(an.transcript_continued_in(normal))

    def test_transcript_starts_with_compact_continuation(self) -> None:
        tx = self.tmp / 'compacted.jsonl'
        tx.write_text('\n'.join([
            json.dumps({'type': 'session-owner', 'sessionId': 'new-1'}),
            json.dumps({'type': 'api-request-route', 'provider': 'anthropic'}),
            json.dumps({
                'type': 'system', 'subtype': 'compact_boundary',
                'logicalParentUuid': '90071b98-e136-4885-a5c3-a609050dfc21',
            }),
        ]) + '\n', encoding='utf-8')
        self.assertTrue(an.transcript_starts_with_compact_continuation(tx))

        no_parent = self.tmp / 'no-parent.jsonl'
        no_parent.write_text(
            json.dumps({'type': 'system', 'subtype': 'compact_boundary'}) + '\n',
            encoding='utf-8',
        )
        self.assertFalse(an.transcript_starts_with_compact_continuation(no_parent))

    def test_register_auto_retires_continued_in_predecessor_and_transfers_inbox(self) -> None:
        import contextlib
        import io
        from unittest import mock

        old_id = '11111111-0000-0000-0000-000000000001'
        new_id = '22222222-0000-0000-0000-000000000002'
        sender_id = '33333333-0000-0000-0000-000000000003'
        shared_pid = 424242

        old_tx = self.tmp / f'{old_id}.jsonl'
        old_tx.write_text(
            json.dumps({'type': 'continued-in', 'continuedInSessionId': new_id}) + '\n'
            + json.dumps({'type': 'cost-state'}) + '\n',
            encoding='utf-8',
        )

        # 注册旧会话并放一封未读信到旧收件箱
        with mock.patch.dict(os.environ, {'AGENTNET_ID': old_id, an.AGENTNET_PID_ENV: str(shared_pid)}), \
                contextlib.redirect_stdout(io.StringIO()):
            an.cmd_register(argparse.Namespace(topics=None, name='old-main'))
            ctx_old = an.Ctx()
            an.merge_info(ctx_old.info_path, {'compact_scan_transcript': str(old_tx)})
            an.write_letter(ctx_old, sender_id, old_id, '重要通知', '请看这里', 'letter', 'th-1', None, None)

        # 新会话以相同 pid 注册：应自动归档旧壳、迁移未读信，且不杀 shared_pid
        killed: list[int] = []
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {'AGENTNET_ID': new_id, an.AGENTNET_PID_ENV: str(shared_pid)}), \
                mock.patch.object(an, 'terminate_pid', lambda p: (killed.append(p), (True, 'mock'))[1]), \
                contextlib.redirect_stdout(buf):
            an.cmd_register(argparse.Namespace(topics=None, name='new-main'))

        self.assertEqual(killed, [], '共用 pid 绝不能在自动归档旧壳时被终止')
        ctx_new = an.Workspace(an.Ctx().slug)
        self.assertFalse((ctx_new.agents_dir / old_id).exists(), '旧壳应已移入 archive/')
        archived = an.archived_copy(ctx_new, old_id)
        self.assertIsNotNone(archived)
        assert archived is not None
        arch_meta, _ = an.read_info(archived / 'info.md')
        self.assertEqual(arch_meta.get('continued_in'), new_id)
        self.assertEqual(len(an.inbox_letters(ctx_new, new_id)), 1, '旧收件箱未读信应已迁移到新会话')
        self.assertIn(new_id[:8], buf.getvalue())

        # 发信与回信到旧 id 均应明确拒收并提示新 id（不再建议 restore 旧壳）
        _, why_resolve = an.resolve_target(ctx_new, old_id[:8], allow_archived=False)
        self.assertIsNotNone(why_resolve)
        assert why_resolve is not None
        self.assertIn(new_id[:8], why_resolve)
        self.assertIn(new_id, why_resolve)

        why_deliver = an.undeliverable_reason(ctx_new, old_id, force=False)
        self.assertIsNotNone(why_deliver)
        assert why_deliver is not None
        self.assertIn(new_id[:8], why_deliver)
        self.assertIsNone(an.undeliverable_reason(ctx_new, old_id, force=True))

    def test_session_start_auto_retires_compact_rotation_without_continued_in(self) -> None:
        """自动压缩换 ID 时旧会话记录没有 continued-in，但新记录开头有 compact_boundary + logicalParentUuid。"""
        import contextlib
        import io
        from unittest import mock

        old_id = '44444444-0000-0000-0000-000000000004'
        new_id = '55555555-0000-0000-0000-000000000005'
        sender_id = '66666666-0000-0000-0000-000000000006'
        shared_pid = 515151

        old_tx = self.tmp / f'{old_id}.jsonl'
        old_tx.write_text(json.dumps({'type': 'cost-state'}) + '\n', encoding='utf-8')
        new_tx = self.tmp / f'{new_id}.jsonl'
        new_tx.write_text('\n'.join([
            json.dumps({'type': 'session-owner', 'sessionId': new_id}),
            json.dumps({
                'type': 'system', 'subtype': 'compact_boundary',
                'logicalParentUuid': 'parent-uuid-001',
            }),
        ]) + '\n', encoding='utf-8')

        # 构造旧登记（注册更早，无 continued-in，有一封未读信）
        with mock.patch.dict(os.environ, {'AGENTNET_ID': old_id, an.AGENTNET_PID_ENV: str(shared_pid)}), \
                contextlib.redirect_stdout(io.StringIO()):
            an.cmd_register(argparse.Namespace(topics=None, name=None))
            ctx_old = an.Ctx()
            earlier = an.now() - timedelta(minutes=10)
            an.merge_info(ctx_old.info_path, {
                'registered_at': earlier, 'last_active': earlier,
                'compact_scan_transcript': str(old_tx),
            })
            an.write_letter(ctx_old, sender_id, old_id, '压缩前漏信', '正文', 'letter', 'th-2', None, None)

        # 新会话通过 SessionStart 钩子接入
        payload = json.dumps({'session_id': new_id, 'transcript_path': str(new_tx)})
        buf = io.StringIO()
        killed: list[int] = []
        with mock.patch.dict(os.environ, {an.AGENTNET_PID_ENV: str(shared_pid)}), \
                mock.patch.object(os.environ, 'get', wraps=os.environ.get):
            os.environ.pop('AGENTNET_ID', None)
            with mock.patch.object(sys, 'stdin', io.StringIO(payload)), \
                    mock.patch.object(an, 'terminate_pid', lambda p: (killed.append(p), (True, 'mock'))[1]), \
                    contextlib.redirect_stdout(buf):
                an.cmd_hook(argparse.Namespace(event='session-start'))

        self.assertEqual(killed, [])
        ws = an.Workspace(an.Ctx().slug)
        self.assertFalse((ws.agents_dir / old_id).exists(), '自动压缩后旧壳应已自动归档')
        self.assertEqual(len(an.inbox_letters(ws, new_id)), 1, '旧收件箱未读信应已转入新会话')
        out = buf.getvalue()
        self.assertIn(old_id[:8], out)
        self.assertIn('1 封未读信', out)

    def test_stale_same_pid_takeover_without_transcript_and_ephemeral_subsession(self) -> None:
        """无任何会话记录文件时，超时同 pid 接管仍能识别后继、拒投旧壳、sweep 归档并转信；
        同时短命子调用（注册晚于父会话）绝不反客为主，且不被父 pid 救活。"""
        import contextlib
        import io

        old_id = '77777777-0000-0000-0000-000000000007'
        new_id = '88888888-0000-0000-0000-000000000008'
        sub_id = '99999999-0000-0000-0000-000000000009'
        sender_id = 'aaaaaaaa-0000-0000-0000-000000000001'
        live_pid = os.getpid()

        self.register(name='sender')
        ctx = self.ctx()
        ref = an.now()

        # 1. old_id：更早注册、静默 3 小时、无 poller、与 live_pid 同进程、收件箱有 1 封未读信
        (ctx.agents_dir / old_id / 'inbox').mkdir(parents=True, exist_ok=True)
        an.merge_info(ctx.info_path_of(old_id), {
            'id': old_id, 'workspace': ctx.slug, 'kind': 'claude-code',
            'cwd': str(self.tmp), 'status': an.STATUS_ACTIVE, 'pid': live_pid,
            'registered_at': ref - timedelta(hours=5),
            'last_active': ref - timedelta(hours=3),
        })
        an.write_letter(ctx, sender_id, old_id, '发给旧壳', '内容', 'letter', 'th-3', None, None)

        # 2. new_id：晚于 old_id 注册、刚刷新心跳、同 live_pid（当前真正主人）
        (ctx.agents_dir / new_id / 'inbox').mkdir(parents=True, exist_ok=True)
        an.merge_info(ctx.info_path_of(new_id), {
            'id': new_id, 'workspace': ctx.slug, 'kind': 'claude-code',
            'cwd': str(self.tmp), 'status': an.STATUS_ACTIVE, 'pid': live_pid,
            'registered_at': ref - timedelta(hours=2),
            'last_active': ref,
        })

        # 3. sub_id：晚于 new_id 注册的短命子调用，已静默 1 小时（绝不能把 new_id 当成被接续者）
        (ctx.agents_dir / sub_id / 'inbox').mkdir(parents=True, exist_ok=True)
        an.merge_info(ctx.info_path_of(sub_id), {
            'id': sub_id, 'workspace': ctx.slug, 'kind': 'claude-code',
            'cwd': str(self.tmp), 'status': an.STATUS_ACTIVE, 'pid': live_pid,
            'registered_at': ref - timedelta(hours=1, minutes=5),
            'last_active': ref - timedelta(hours=1),
        })

        # new_id 自己完全正常可投
        self.assertIsNone(an.pid_owned_by_other_active(ctx, new_id, an.read_info(ctx.info_path_of(new_id))[0], at=ref))
        self.assertIsNone(an.undeliverable_reason(ctx, new_id, force=False))

        # old_id 被判已接续到 new_id，投递被拒且提示新 id
        why_old = an.undeliverable_reason(ctx, old_id, force=False)
        self.assertIsNotNone(why_old)
        assert why_old is not None
        self.assertIn(new_id[:8], why_old)

        # sub_id 不被父 pid 救活，投递被拒为 presumed-dead（不误报为接续到 new_id）
        why_sub = an.undeliverable_reason(ctx, sub_id, force=False)
        self.assertIsNotNone(why_sub)
        assert why_sub is not None
        self.assertIn('presumed-dead', why_sub)

        # who --alive 只含 new_id 与 sender，不含 old_id 和 sub_id
        who_buf = io.StringIO()
        with contextlib.redirect_stdout(who_buf):
            an.cmd_who(argparse.Namespace(alive=True, topic=None, workspace=None, include_archived=False))
        who_out = who_buf.getvalue()
        self.assertIn(new_id[:8], who_out)
        self.assertNotIn(old_id[:8], who_out)
        self.assertNotIn(sub_id[:8], who_out)

        # sweep：归档 old_id（记 continued_in=new_id 并转信到 new_id）；sub_id 若超归档阈值则普通归档不写 continued_in
        an.merge_info(ctx.info_path_of(sub_id), {'last_active': ref - timedelta(hours=3)})
        with contextlib.redirect_stdout(io.StringIO()):
            an.cmd_sweep(argparse.Namespace(dry_run=False, quiet=False))

        self.assertFalse((ctx.agents_dir / old_id).exists())
        self.assertFalse((ctx.agents_dir / sub_id).exists())
        self.assertTrue((ctx.agents_dir / new_id).exists(), '当前主人绝不能被 sweep 误归档')
        self.assertEqual(len(an.inbox_letters(ctx, new_id)), 1, 'sweep 应把旧壳未读信转给新会话')

        old_arch = an.archived_copy(ctx, old_id)
        sub_arch = an.archived_copy(ctx, sub_id)
        assert old_arch is not None and sub_arch is not None
        self.assertEqual(an.read_info(old_arch / 'info.md')[0].get('continued_in'), new_id)
        self.assertIsNone(an.read_info(sub_arch / 'info.md')[0].get('continued_in'))

    def test_kill_reset_and_archive_protect_shared_pid(self) -> None:
        """共用 pid 时：kill / reset / 看板 kill 必须拒绝；archive --force 只归档不杀共用 pid；
        已接续旧壳无需 --force 即可安全归档（且手工 archive 不搬运旧信箱）。"""
        import contextlib
        import io
        from unittest import mock

        shared_pid = 616161
        peer_a = 'a1111111-0000-0000-0000-000000000001'
        peer_b = 'b2222222-0000-0000-0000-000000000002'
        self.register(name='caller')
        ctx = self.ctx()
        ref = an.now()

        for aid, extra in (
            (peer_a, {'spawn_recipe': {'mode': 'tab', 'window': '', 'role': 'peer', 'name': 'a', 'topics': []}}),
            (peer_b, {}),
        ):
            (ctx.agents_dir / aid / 'inbox').mkdir(parents=True, exist_ok=True)
            an.merge_info(ctx.info_path_of(aid), {
                'id': aid, 'workspace': ctx.slug, 'kind': 'claude-code',
                'cwd': str(self.tmp), 'status': an.STATUS_ACTIVE,
                'pid': shared_pid, 'registered_at': ref, 'last_active': ref, **extra,
            })

        killed: list[int] = []
        with mock.patch.object(an, 'terminate_pid', lambda p: (killed.append(p), (True, 'mock'))[1]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                an.cmd_kill(an.build_parser().parse_args(['kill', peer_a[:8]]))
            with self.assertRaises(SystemExit):
                an.cmd_reset(an.build_parser().parse_args(['reset', peer_a[:8], '--task', 'redo']))
            res = an.run_console_action(ctx, {'verb': 'kill', 'target': peer_a[:8]})
            self.assertIn('拒绝终止', res)
            self.assertEqual(killed, [], '共用 pid 绝不能被 kill / reset / 看板 kill 终止')

            # archive --force 安全归档 peer_a，跳过 terminate_pid(shared_pid)
            an.cmd_archive(an.build_parser().parse_args(['archive', '--force', peer_a[:8]]))
        self.assertEqual(killed, [], 'archive --force 对共用 pid 只能归档登记、不得杀进程')
        self.assertFalse((ctx.agents_dir / peer_a).exists())
        self.assertTrue((ctx.agents_dir / peer_b).exists())

        # 已接续旧壳（无需 --force）：直接 archive 成功，不杀 pid，且手工 archive 保留旧信在归档里不转信
        peer_c = 'c3333333-0000-0000-0000-000000000003'
        (ctx.agents_dir / peer_c / 'inbox').mkdir(parents=True, exist_ok=True)
        an.merge_info(ctx.info_path_of(peer_c), {
            'id': peer_c, 'workspace': ctx.slug, 'kind': 'claude-code',
            'cwd': str(self.tmp), 'status': an.STATUS_ACTIVE,
            'pid': shared_pid, 'registered_at': ref - timedelta(hours=2),
            'last_active': ref - timedelta(hours=1),
        })
        an.write_letter(ctx, self.agent_id, peer_c, '已手工读过', '不转', 'letter', 'th-4', None, None)

        with mock.patch.object(an, 'terminate_pid', lambda p: (killed.append(p), (True, 'mock'))[1]), \
                contextlib.redirect_stdout(io.StringIO()):
            an.cmd_archive(an.build_parser().parse_args(['archive', peer_c[:8]]))
        self.assertEqual(killed, [])
        self.assertFalse((ctx.agents_dir / peer_c).exists())
        self.assertEqual(len(an.inbox_letters(ctx, peer_b)), 0, '手工 archive 不应把旧信强转给新会话')
        c_arch = an.archived_copy(ctx, peer_c)
        assert c_arch is not None
        self.assertEqual(an.read_info(c_arch / 'info.md')[0].get('continued_in'), peer_b)

    def test_continuation_chain_and_restore_warning(self) -> None:
        """多跳接续链 A -> B -> C 解析到 C，带环不死循环，restore 已接续旧壳输出告警。"""
        import contextlib
        import io

        a_id = 'd1111111-0000-0000-0000-000000000001'
        b_id = 'd2222222-0000-0000-0000-000000000002'
        c_id = 'd3333333-0000-0000-0000-000000000003'
        self.register(name='caller')
        ctx = self.ctx()
        ref = an.now()

        for aid in (a_id, b_id, c_id):
            (ctx.agents_dir / aid / 'inbox').mkdir(parents=True, exist_ok=True)
            an.merge_info(ctx.info_path_of(aid), {
                'id': aid, 'workspace': ctx.slug, 'kind': 'claude-code',
                'cwd': str(self.tmp), 'status': an.STATUS_ACTIVE,
                'pid': 0, 'registered_at': ref, 'last_active': ref,
            })
        an.archive_agent(ctx, a_id, 'test', f'continued in {b_id[:8]}', extra_meta={'continued_in': b_id})
        an.archive_agent(ctx, b_id, 'test', f'continued in {c_id[:8]}', extra_meta={'continued_in': c_id})

        self.assertEqual(an.resolve_continuation_chain(ctx, a_id), c_id)

        # 环保护：C -> A 不死循环
        an.merge_info(ctx.info_path_of(c_id), {'continued_in': a_id})
        self.assertEqual(an.resolve_continuation_chain(ctx, a_id), c_id)

        restore_buf = io.StringIO()
        with contextlib.redirect_stdout(restore_buf):
            an.cmd_restore(argparse.Namespace(target=a_id[:8]))
        self.assertIn('[WARN]', restore_buf.getvalue())
        self.assertIn(b_id[:8], restore_buf.getvalue())


if __name__ == '__main__':
    unittest.main(verbosity=2)
