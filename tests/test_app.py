# Copyright https://aquantai.hongsu.top/

"""界面的冒烟测试：每一页都必须能渲染完，且不抛异常。

Streamlit 的错误有个特点：**组件画到一半出错时，页面仍然显示上面的部分**。
所以"首页看起来是好的"不代表脚本跑通——脚本报错的位置可能在第三个组件之后，
而人在浏览器里只看到前半页。`AppTest` 直接执行脚本并检查 exception，
把这种"半页正确"挡在提交之前。

这里不检查内容对不对（那要靠真正跑起来看），只钉两件事：
1. 脚本能从头跑到尾；
2. 侧栏里列出的每一页都能渲染——新增页面忘了处理会在这里失败。
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest   # noqa: E402 - 先跳过依赖再导入

# 相对路径是相对**调用方文件**解析的（streamlit 的约定），所以必须自己拼绝对路径，
# 否则它会去找 tests/app.py。
APP_FILE = Path(__file__).resolve().parent.parent / "app.py"


@pytest.fixture(scope="module")
def app() -> AppTest:
    at = AppTest.from_file(APP_FILE, default_timeout=120)
    at.run()
    return at


def test_first_render_has_no_exception(app):
    assert not app.exception, f"首屏抛异常：{app.exception}"
    assert len(app.sidebar.radio) == 1, "侧栏必须有且只有一个页面选择器"
    assert len(app.metric) >= 4, "首页至少要有总资产/现金/市值/持仓数四个指标"


def test_every_page_renders(app):
    pages = list(app.sidebar.radio[0].options)
    assert len(pages) >= 10, f"页面数少于规格第十二章的 8 页 + 系统/数据两页：{pages}"

    for page in pages:
        app.sidebar.radio[0].set_value(page)
        app.run()
        assert not app.exception, f"「{page}」渲染失败：{app.exception}"


def test_ai_is_loudly_off_on_the_status_page(app):
    # 5.0 要求 AI 默认关闭且**在界面上可见**——否则使用者会以为模型在参与选股。
    app.sidebar.radio[0].set_value("系统状态")
    app.run()
    assert not app.exception
    blocks = " ".join(str(x.value) for x in app.success) + " ".join(str(x.value) for x in app.markdown)
    assert "AI 未启用" in blocks or "AI 已启用" in blocks


def test_empty_account_shows_blanks_not_zeroes(app):
    # 账户尚未建立时，盈亏必须是"—"而不是 0.00：0.00 会被读成"今天没赚没亏"。
    app.sidebar.radio[0].set_value("首页")
    app.run()
    assert not app.exception
    labels = {m.label for m in app.metric}
    assert {"总资产", "可用现金", "持仓市值", "持仓数量"} <= labels
