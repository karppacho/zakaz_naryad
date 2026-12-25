import importlib.util
import logging
import os
from base64 import b64encode
from pathlib import Path
from shutil import which
from subprocess import run
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest

from zakaz import contract_check_browser, one_c_worker
from zakaz.contract_check_source import ContractSourceError

GRID = "form12_Список"
DIALOG = "form14"
CALLER = "openedCell_cmd_00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize(
    ("exit_code", "receipt", "expected_log", "no_dispatch"),
    [
        (0, b"invoked\r\n", None, False),
        (0, b"ready\r\n", "native format dropdown failed", False),
        (1, b"format-target-changed\r\n", "native format dropdown format-target-changed", True),
        (1, b"format-tab-unavailable\r\n", "native format dropdown format-tab-unavailable", True),
        (1, b"browser-tab-changed\r\n", "native format dropdown browser-tab-changed", False),
        (1, b"fixture-internal-data\r\n", "native format dropdown failed", False),
    ],
)
def test_native_format_uses_one_owned_subprocess_and_never_treats_probe_as_action(
    tmp_path, monkeypatch, caplog, exit_code, receipt, expected_log, no_dispatch,
):
    helper = tmp_path / "contract_pager.ps1"
    helper.write_text("# fixture", encoding="utf-8")
    profile = tmp_path / "isolated-chrome"
    backend = one_c_worker._BrowserSession(profile, tmp_path, "")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setattr(one_c_worker.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    spawned = []

    class Process:
        returncode = None

        def __init__(self, args, **kwargs):
            assert args[1:5] == ["-NoProfile", "-NonInteractive", "-File", str(helper)]
            assert args[7:] == [
                "-ProfilePath", str(profile), "-Base", "Beta", "-Form", "statuses", "-GridId", GRID,
                "-Direction", "format", "-DialogPrefix", DIALOG, "-CallerId", CALLER,
            ]
            assert kwargs["stdin"] == one_c_worker.subprocess.DEVNULL
            spawned.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def poll(self):
            return self.returncode

        def communicate(self):
            return receipt, None

    monkeypatch.setattr(one_c_worker.subprocess, "Popen", Process)
    steps = backend._native_contract_format("Beta", "statuses", GRID, DIALOG, CALLER)
    assert next(steps) is None
    assert next(steps) is None
    spawned[0].returncode = exit_code
    if expected_log:
        with caplog.at_level(logging.INFO), pytest.raises(ContractSourceError, match="выбора формата") as failure:
            next(steps)
        assert isinstance(failure.value, contract_check_browser.NativeExportNotDispatched) == no_dispatch
        assert expected_log in caplog.text
        assert "fixture-internal-data" not in caplog.text
    else:
        with pytest.raises(StopIteration):
            next(steps)
    assert len(spawned) == 1


def test_missing_format_helper_is_known_not_dispatched(tmp_path):
    backend = one_c_worker._BrowserSession(tmp_path / "isolated-chrome", tmp_path, "")
    with pytest.raises(contract_check_browser.NativeExportNotDispatched, match="не найден помощник"):
        next(backend._native_contract_format("Beta", "statuses", GRID, DIALOG, CALLER))


def test_format_probe_refuses_invalid_owner_binding_before_browser_discovery(tmp_path):
    pytest.importorskip("_winapi")
    script = Path(__file__).resolve().parents[1] / "tools/windows_1c/contract_pager.ps1"
    result = run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(script),
         "-OwnerPid", "1", "-ProfilePath", str(tmp_path), "-Base", "Beta", "-Form", "statuses",
         "-GridId", GRID, "-Direction", "format", "-DialogPrefix", DIALOG, "-CallerId", "unexpected",
         "-ProbeOnly"],
        capture_output=True, timeout=30, creationflags=one_c_worker.subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 1
    assert result.stdout.strip() == b"bad-arguments"


@pytest.mark.parametrize(("exit_code", "receipt", "expected"), [
    (0, b"ready\r\n", True),
    (0, b"invoked\r\n", False),
    (0, b"ready\r\ninvoked\r\n", False),
    (1, b"ready\r\n", False),
    (1, b"caption-scope-unavailable\r\n", False),
])
def test_caption_callback_is_passive_and_requires_an_exact_success_receipt(
    tmp_path, monkeypatch, exit_code, receipt, expected,
):
    helper = tmp_path / "contract_pager.ps1"
    helper.write_text("# fixture", encoding="utf-8")
    backend = one_c_worker._BrowserSession(tmp_path / "isolated-chrome", tmp_path, "")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setattr(one_c_worker.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    process = MagicMock(returncode=exit_code)
    process.poll.side_effect = [None, exit_code, exit_code]
    process.communicate.return_value = (receipt, None)
    spawn = MagicMock(return_value=process)
    monkeypatch.setattr(one_c_worker.subprocess, "Popen", spawn)

    steps = backend._native_contract_caption("Beta", "statuses", GRID, DIALOG, CALLER)
    assert next(steps) is None
    with pytest.raises(StopIteration) as result:
        next(steps)
    assert result.value.value is expected
    spawn.assert_called_once()
    assert spawn.call_args.args[0][-11:] == [
        "-Form", "statuses", "-GridId", GRID, "-Direction", "caption",
        "-DialogPrefix", DIALOG, "-CallerId", CALLER, "-ProbeOnly",
    ]


def test_caption_helper_requires_explicit_probe_only_mode(tmp_path):
    pytest.importorskip("_winapi")
    script = Path(__file__).resolve().parents[1] / "tools/windows_1c/contract_pager.ps1"
    result = run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(script),
         "-OwnerPid", "1", "-ProfilePath", str(tmp_path), "-Base", "Beta", "-Form", "statuses",
         "-GridId", GRID, "-Direction", "caption", "-DialogPrefix", DIALOG, "-CallerId", CALLER],
        capture_output=True, timeout=30, creationflags=one_c_worker.subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 1
    assert result.stdout.strip() == b"bad-arguments"


@pytest.mark.parametrize(("scenario", "receipt"), [
    ("unrelated-window-input", b"ready"),
    ("format-value-changed", b"format-target-changed"),
    ("editor-replaced", b"format-target-changed"),
    ("document-replaced", b"format-target-changed"),
    ("document-hidden", b"format-target-changed"),
    ("caption-tab-unavailable", b"ready"),
    ("caption-tab-changed", b"ready"),
    ("format-tab-unavailable", b"format-tab-unavailable"),
    ("format-tab-changed", b"format-tab-unavailable"),
    ("format-global-input", b"format-focus-or-input-changed"),
])
def test_native_caption_rechecks_the_target_without_requiring_browser_tab_selection(scenario, receipt):
    pytest.importorskip("_winapi")
    helper = Path(__file__).resolve().parents[1] / "tools/windows_1c/contract_pager.ps1"
    # Execute just the native tab/input checks and dispatch block against inert observations.
    # Opening the helper itself would query the running Windows/Chrome processes.
    script = r"""
$ErrorActionPreference = 'Stop'
$tokens = $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:ZAKAZ_TEST_CAPTION_MODULE, [ref] $tokens, [ref] $errors)
if ($errors.Count) { throw 'Unexpected helper parse errors' }
$blocks = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.IfStatementAst] -and
        $node.Clauses[0].Item1.Extent.Text -eq '$dialogOperation' -and
        $node.Extent.Text -match '\$currentTarget = Get-NativeFormatTarget'
}, $true))
if ($blocks.Count -ne 1) { throw 'Expected one native dispatch gate' }
$setupGates = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.IfStatementAst] -and
        $node.Extent.Text -match '\$(?:selectedTab = Get-SelectedBrowserTab|inputBefore = if)'
}, $true))
if (-not $setupGates.Count) { throw 'Expected native tab and input baseline checks' }

$scenario = $env:ZAKAZ_TEST_CAPTION_CASE
$dialogOperation = $true
$Direction = if ($scenario -like 'format-tab-*' -or $scenario -eq 'format-global-input') {
    'format'
} else { 'caption' }
$ProbeOnly = $Direction -eq 'caption'
$windows = @([pscustomobject]@{ Current = @{ NativeWindowHandle = 1 } })
$documents = @([pscustomobject]@{ Id = 'document'; Current = @{ IsOffscreen = $false } })
$snapshots = 0
$tabReads = 0

# These are mock values, not P/Invoke. Even a read of the global state
# during caption is a failure of this fixture.
Add-Type -TypeDefinition @'
using System;
public static class ContractPagerWindowsArguments {
    private static uint inputCount;
    public static IntPtr GetForegroundWindow() {
        if (!IsFormatScenario())
            throw new InvalidOperationException("Caption read global foreground");
        return new IntPtr(1);
    }
    public static uint ReadInputStamp() {
        if (!IsFormatScenario())
            throw new InvalidOperationException("Caption read global input");
        return ++inputCount;
    }
    private static bool IsFormatScenario() {
        var scenario = Environment.GetEnvironmentVariable("ZAKAZ_TEST_CAPTION_CASE");
        return scenario.StartsWith("format-tab-") || scenario == "format-global-input";
    }
}
'@
function Stop-Pager([string] $Code) { [Console]::WriteLine($Code); exit 1 }
function Get-FormNodes($Document) { $Document }
function Get-TargetDocuments {
    if ($scenario -eq 'document-replaced') {
        return [pscustomobject]@{ Id = 'other-document'; Current = @{ IsOffscreen = $false } }
    }
    if ($scenario -eq 'document-hidden') {
        return [pscustomobject]@{ Id = 'document'; Current = @{ IsOffscreen = $true } }
    }
    return $documents[0]
}
function Test-SameNode($First, $Second) { return $First.Id -ceq $Second.Id }
function Get-SelectedBrowserTab($Window) {
    $script:tabReads++
    if ($scenario -like '*-tab-unavailable') { return }
    if ($tabReads -gt 1 -and $scenario -like '*-tab-changed') { return 'other-tab' }
    return 'own-tab'
}
function Get-NativeFormatTarget($Nodes, $Title) {
    $script:snapshots++
    $identity = if ($snapshots -eq 2 -and $scenario -eq 'editor-replaced') { 'other-editor' } else { 'real-editor' }
    $editorValue = if ($snapshots -eq 2 -and $scenario -eq 'format-value-changed') { 'new-format' } else { 'format' }
    return [pscustomobject]@{ Identity = $identity; EditorValue = $editorValue }
}
$nodes = Get-FormNodes $documents[0]
foreach ($gate in $setupGates) { . ([scriptblock]::Create($gate.Extent.Text)) }
& ([scriptblock]::Create($blocks[0].Extent.Text))
throw 'Native dispatch did not stop as expected'
"""
    encoded = b64encode(script.encode("utf-16-le")).decode("ascii")
    result = run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, timeout=30, creationflags=one_c_worker.subprocess.CREATE_NO_WINDOW,
        env=dict(os.environ, ZAKAZ_TEST_CAPTION_MODULE=str(helper), ZAKAZ_TEST_CAPTION_CASE=scenario),
    )
    assert result.returncode == (0 if receipt == b"ready" else 1), result.stderr
    assert result.stdout.strip() == receipt


def test_caption_receipt_checks_editor_value_and_page_focus_at_acceptance_only():
    if not (node := which("node")):
        pytest.skip("Node is needed to exercise the DOM verification expressions without a browser")
    source = Path(contract_check_browser.__file__).read_text(encoding="utf-8")
    gate = source.split("    if (operation === 'export_caption_start') {", 1)[1]
    gate = gate.split("    if (operation === 'export_caption_discard')", 1)[0]
    script = r"""
const assert = require('node:assert/strict');
function runGate(scenario) {
    const format = {id:'form14_DocumentTypeElement_i0', value:'initial'};
    const document = {activeElement:format};
    const panel = {format, heading:{}, waiting:['caption-unreadable']};
    const gridId = 'form12_List';
    const screen = () => ['export_loading', '', 'own-tab'];
    const captionSignature = () => 'original';
    const guard = {
        exportDialog:panel, exportGrid:{id:gridId}, exportCaller:{id:'own-tab'},
        origin:() => true, ownsExportGrid:() => true, state:() => !guard.interrupted,
        sameCaptionSnapshot:(reserved, current) => reserved.panel === current
            && reserved.signature === captionSignature(current.heading),
    };
    const apply = operation => {
    if (operation === 'export_caption_start') {
"""
    script += gate
    script += r"""
    };
    assert.deepEqual(apply('export_caption_start'), ['form14', 'own-tab'], scenario);
    if (scenario === 'value') format.value = 'new';
    if (scenario === 'focus') document.activeElement = {id:'other-control'};
    if (scenario === 'editor') guard.exportDialog = {...panel, format:{...format}};
    if (scenario === 'trusted-input') guard.interrupted = true;
    const established = apply('export_caption_accept');
    assert.equal(established, scenario === 'unchanged', scenario);
    if (established) {
        // A later legitimate format selection must not invalidate caption ownership.
        format.value = 'new';
        assert.equal(guard.sameCaptionSnapshot(guard.captionReceipt, guard.exportDialog), true);
    }
}
for (const scenario of ['unchanged', 'value', 'focus', 'editor', 'trusted-input']) runGate(scenario);
"""
    result = run([node, "-"], input=script, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("builder", ["build_local_bot_test", "build_windows_1c"])
def test_installed_windows_kit_contains_the_exact_format_helper(tmp_path, builder):
    tools = Path(__file__).resolve().parents[1] / "tools"
    spec = importlib.util.spec_from_file_location(builder, tools / f"{builder}.py")
    packer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(packer)
    archive_path = tmp_path / "kit.zip"
    packer.build_archive(archive_path)
    with ZipFile(archive_path) as archive:
        entry, = [name for name in archive.namelist() if name.endswith("/contract_pager.ps1")]
        assert archive.read(entry) == (tools / "windows_1c/contract_pager.ps1").read_bytes()
