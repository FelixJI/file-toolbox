"""file-toolbox 命令行总入口。"""

import logging
import sys

import typer

from file_toolbox import __version__
from file_toolbox.cli.document_batch_cmd import COMMAND_NAME, document_batch_app
from file_toolbox.cli.excel_merge_cmd import excel_merge
from file_toolbox.cli.invoice_cmd import invoice
from file_toolbox.cli.markdown_cmd import markdown_convert
from file_toolbox.cli.mkdir_cmd import mkdir
from file_toolbox.cli.op_parser import OpParseError
from file_toolbox.cli.pdf_cmd import pdf
from file_toolbox.cli.pdf_sort_cmd import pdf_sort
from file_toolbox.cli.plan_schedule_cmd import plan_schedule
from file_toolbox.cli.rename_cmd import rename
from file_toolbox.cli.replace_cmd import replace
from file_toolbox.common.logging_config import configure_logging
from file_toolbox.common.tool_registry import TOOL_SPECS

# 能力说明由统一工具登记派生:仅列出具备真实 CLI 子命令的工具
# (考勤汇总目前仅 GUI),不在此维护第二份能力清单。
_CLI_CAPABILITIES = "、".join(spec.capability for spec in TOOL_SPECS if spec.cli_command)

# OpParseError 属于用户输入错误,不应以 Python traceback 暴露给终端用户。
# pretty_exceptions_enable=False 关闭 Typer 对它的彩色堆栈包装,改由这里统一处理。
app = typer.Typer(
    name="file-toolbox",
    help=f"批量文件工具箱:{_CLI_CAPABILITIES}",
    invoke_without_command=True,
    pretty_exceptions_show_locals=False,
)


@app.command()
def gui() -> None:
    """启动图形界面。"""
    try:
        from file_toolbox.gui_entry import main as run_gui

        run_gui()
    except ImportError as e:
        typer.secho(
            "GUI 不可用,请安装: pip install 'file-toolbox[gui]'", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(1) from e


# 共享工具登记对应的命令保持平铺；纯 CLI 工作流有独立命名空间。
app.command(name="rename")(rename)
app.command(name="mkdir")(mkdir)
app.command(name="pdf")(pdf)
app.command(name="pdf-sort")(pdf_sort)
app.command(name="replace")(replace)
app.command(name="invoice")(invoice)
app.command(name="excel-merge")(excel_merge)
app.command(name="plan-schedule")(plan_schedule)
app.command(name="markdown-convert")(markdown_convert)
app.add_typer(document_batch_app, name=COMMAND_NAME)


@app.callback()
def main_callback(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", help="显示版本"),
) -> None:
    """批量文件工具箱。"""
    if version:
        typer.echo(__version__)
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit()


def main() -> None:
    """CLI 统一入口,把 OpParseError 转成友好中文提示而非 Python traceback。

    `file-toolbox` 命令(pyproject console_script 指向本函数)与
    `python -m file_toolbox` 两条路径都经此入口。退出码两条路径都接:
    typer 0.27 的 standalone_mode=False 把命令内 `raise typer.Exit(code)` 转成
    app() 的返回值(而非重新抛出),必须消费返回值,否则错误路径会以 0 退出;
    同时保留 except typer.Exit 兜底,兼容未来版本改为抛出的行为。
    """
    args = sys.argv[1:]
    if args[:1] == ["--"]:
        args = args[1:]
    if args[:1] == [COMMAND_NAME]:
        # 这个入口连 cwd 下的应用日志也不能创建；Typer 原生处理参数错误。
        app()
        return
    configure_logging(mode="cli")
    logger = logging.getLogger(__name__)
    try:
        rv = app(standalone_mode=False)
    except OpParseError as e:
        logger.warning("CLI 参数文件解析失败: %s", e)
        typer.secho(f"错误:{e}", fg=typer.colors.RED, err=True)
        raise SystemExit(1) from e
    except typer.Exit as e:
        raise SystemExit(e.exit_code) from e
    if rv:
        # None(无返回值命令)与 0 均为成功;非 0 按该退出码退出
        raise SystemExit(rv)


if __name__ == "__main__":  # pragma: no cover
    main()
