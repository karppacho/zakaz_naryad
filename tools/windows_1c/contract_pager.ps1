param(
    [string] $OwnerPid,
    [string] $ProfilePath,
    [string] $Base,
    [string] $Form,
    [string] $GridId,
    [string] $Direction,
    [string] $DialogPrefix,
    [string] $CallerId,
    [switch] $ProbeOnly
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Stop-Pager([string] $Code) {
    [Console]::WriteLine($Code)
    exit 1
}

function Get-GridStart($Grid) {
    $cache = [System.Windows.Automation.CacheRequest]::new()
    $cache.Add($element::IsOffscreenProperty)
    $cache.Add($element::BoundingRectangleProperty)
    $cache.Add($element::NameProperty)
    $cached = $cache.Activate()
    try {
        $cells = @($Grid.FindAll($scope::Children, $all) |
            ForEach-Object { $_.Cached } |
            Where-Object { -not $_.IsOffscreen -and -not $_.BoundingRectangle.IsEmpty })
    } finally {
        $cached.Dispose()
    }
    if (-not $cells.Count) { return }
    # Use coordinates only to order visible cells. Layout movement alone is not a turn.
    $firstRows = @($cells |
        Group-Object { [Math]::Round($_.BoundingRectangle.Top) } |
        Sort-Object { [double] $_.Name } |
        Select-Object -First 3)
    $rows = foreach ($row in $firstRows) {
        $names = @($row.Group | Sort-Object { $_.BoundingRectangle.Left } |
            ForEach-Object { [string] $_.Name })
        if (@($names | Where-Object { $_.Length -gt 0 }).Count) {
            # Length prefix preserves cell boundaries without reserving characters.
            ($names | ForEach-Object { $_.Length.ToString() + ':' + $_ }) -join ''
        }
    }
    if ($rows) { return ($rows -join "`n") }
}

function Get-SelectedBrowserTab($Window) {
    $tabs = @($Window.FindAll($scope::Descendants, $tabCondition) | Where-Object {
        $selection = $null
        -not $_.Current.IsOffscreen -and $_.TryGetCurrentPattern($selectionPattern, [ref] $selection) -and
            $selection.Current.IsSelected
    })
    if ($tabs.Count -eq 1) { return ($tabs[0].GetRuntimeId() -join ',') }
}

function Test-VisibleControl($Node) {
    if (-not $Node) { return $false }
    $current = $Node.Current
    return -not $current.IsOffscreen -and -not $current.IsPassword -and
        $current.BoundingRectangle.Width -gt 0 -and $current.BoundingRectangle.Height -gt 0
}

function Get-AncestorById($Node, [string] $Id) {
    for ($hop = 0; $Node -and $hop -lt 24; $hop++) {
        if ($Node.Current.ControlType -eq $control::Document) { break }
        if ($Node.Current.AutomationId -ceq $Id) { return $Node }
        $Node = $walker.GetParent($Node)
    }
}

function Get-AncestorByClass($Node, [string[]] $Classes) {
    for ($hop = 0; $Node -and $hop -lt 24; $hop++) {
        if ($Node.Current.ControlType -eq $control::Document) { break }
        $tokens = $Node.Current.ClassName -split '\s+'
        if (-not @($Classes | Where-Object { $_ -cnotin $tokens }).Count) { return $Node }
        $Node = $walker.GetParent($Node)
    }
}

function Test-SameNode($First, $Second) {
    return $First -and $Second -and ($First.GetRuntimeId() -join ',') -ceq ($Second.GetRuntimeId() -join ',')
}

function Get-NativeFormatTarget($Nodes, [string] $Title) {
    $ownerTab = @($Nodes | Where-Object { $_.Cached.AutomationId -ceq $CallerId })
    $activeTabs = @($Nodes | Where-Object {
        -not $_.Cached.IsOffscreen -and $_.Cached.ClassName -match '\bopenedItem\b' -and
            $_.Cached.ClassName -match '\bselect\b'
    })
    if ($ownerTab.Count -ne 1 -or $activeTabs.Count -ne 1 -or
        -not (Test-SameNode $ownerTab[0] $activeTabs[0]) -or
        -not (Test-VisibleControl $ownerTab[0]) -or $ownerTab[0].Current.ClassName -cnotmatch '\bdots\b') {
        Stop-Pager 'format-caller-unavailable'
    }
    $titles = @($ownerTab[0].FindAll($scope::Descendants, $property::new($element::NameProperty, $Title)) |
        Where-Object { Test-VisibleControl $_ })
    if ($titles.Count -ne 1) { Stop-Pager 'format-caller-unavailable' }
    # Chromium can omit the underlying grid from UIA while the modal is open.
    # The caller binds GridId in the DOM before arming this exact UIA target.
    $observedGrids = @($Nodes | Where-Object {
        -not $_.Cached.IsOffscreen -and $_.Cached.AutomationId -cmatch '^form\d+_Список$'
    })
    if ($observedGrids.Count -gt 1 -or ($observedGrids.Count -eq 1 -and
        $observedGrids[0].Cached.AutomationId -cne $GridId)) { Stop-Pager 'format-caller-unavailable' }

    $modals = @($Nodes | Where-Object {
        -not $_.Cached.IsOffscreen -and $_.Cached.AutomationId -ceq 'modalSurface'
    })
    if ($modals.Count -ne 1 -or -not (Test-VisibleControl $modals[0]) -or
        $modals[0].Current.ClassName -cnotmatch '\bsurface\b' -or
        $modals[0].Current.ClassName -cnotmatch '\bsurfaceBlack\b' -or
        @($Nodes | Where-Object {
            -not $_.Cached.IsOffscreen -and ($_.Cached.IsPassword -or $_.Cached.ControlType -eq $control::Window -or
                $_.Cached.AutomationId -cmatch '^authWindow|^form\d+_(?:TextDocument|Номер_i0|ТС1_i0|Пробег_i0)$')
        }).Count) { Stop-Pager 'format-dialog-unavailable' }

    $editors = @($Nodes | Where-Object {
        -not $_.Cached.IsOffscreen -and $_.Cached.AutomationId -cmatch '^form\d+_DocumentTypeElement_i0$'
    })
    $formatId = $DialogPrefix + '_DocumentTypeElement'
    $containerId = $DialogPrefix + '_container'
    $containers = @($Nodes | Where-Object { $_.Cached.AutomationId -ceq $containerId })
    $groups = @($Nodes | Where-Object { $_.Cached.AutomationId -ceq $formatId })
    # UIA may omit layout-only ancestors in the flat enumeration while the
    # raw tree still identifies the actual container of both format controls.
    $container = if ($groups.Count -eq 1) { Get-AncestorById $groups[0] $containerId }
    if ($editors.Count -ne 1 -or $editors[0].Current.AutomationId -cne ($formatId + '_i0') -or
        -not (Test-VisibleControl $editors[0]) -or $editors[0].Current.ControlType -ne $control::Edit -or
        -not $editors[0].Current.IsEnabled -or $editors[0].Current.ClassName -cnotmatch '\beditInput\b' -or
        $containers.Count -gt 1 -or $groups.Count -ne 1 -or
        -not (Test-VisibleControl $container) -or $container.Current.ClassName -cnotmatch '\bIWeb\b' -or
        ($containers.Count -eq 1 -and -not (Test-SameNode $container $containers[0])) -or
        -not (Test-SameNode (Get-AncestorById $editors[0] $formatId) $groups[0]) -or
        -not (Test-SameNode (Get-AncestorById $editors[0] $containerId) $container)) {
        Stop-Pager 'format-editor-unavailable'
    }
    $value = $null
    $acceptedFormats = if ($Direction -ceq 'caption') { @('Табличный документ', 'Текстовый документ') }
        else { @('Табличный документ') }
    if (-not $editors[0].TryGetCurrentPattern($valuePattern, [ref] $value)) {
        Stop-Pager 'format-editor-unavailable'
    }
    $editorValue = $value.Current.Value
    if ($editorValue -cnotin $acceptedFormats) { Stop-Pager 'format-editor-unavailable' }

    $cloud = $walker.GetParent($container)
    for ($hop = 0; $cloud -and $hop -lt 12; $hop++) {
        if ($cloud.Current.ControlType -eq $control::Document -or $cloud.Current.ClassName -cmatch '\bcloud\b') { break }
        $cloud = $walker.GetParent($cloud)
    }
    if (-not (Test-VisibleControl $cloud) -or $cloud.Current.ClassName -cnotmatch '\bcloud\b' -or
        $cloud.Current.ClassName -cnotmatch '\bpanelsBorder\b' -or $cloud.Current.ClassName -cnotmatch '\bpanelsShade\b' -or
        (Get-AncestorById $container 'modalSurface') -or
        -not (Test-SameNode (Get-AncestorById $cloud 'mainSurface') (Get-AncestorById $modals[0] 'mainSurface'))) {
        Stop-Pager 'format-dialog-unavailable'
    }
    $headings = @($cloud.FindAll($scope::Descendants, $property::new($element::NameProperty, 'Вывести список')) |
        Where-Object { Test-VisibleControl $_ })
    if ($headings.Count -ne 1) { Stop-Pager 'format-dialog-unavailable' }
    if (@($Nodes | Where-Object { -not $_.Cached.IsOffscreen -and $_.Cached.AutomationId -ceq 'editDropDown' }).Count) {
        Stop-Pager 'format-popup-present'
    }
    $ownerIdentity = @($ownerTab[0], $modals[0], $cloud, $container, $groups[0], $editors[0])
    if ($Direction -ceq 'caption') {
        # The visible text and the editor must belong to the same actual 1C
        # frame. Ignore the offscreen title copy, not the visible caption.
        $box = Get-AncestorByClass $headings[0] @('toplineBox')
        if ($headings[0].Current.ControlType -ne $control::Text -or -not (Test-VisibleControl $box)) {
            Stop-Pager 'caption-scope-unavailable'
        }
        $visibleText = @($box.FindAll($scope::Descendants, $property::new($element::ControlTypeProperty, $control::Text)) |
            Where-Object { (Test-VisibleControl $_) -and -not [string]::IsNullOrWhiteSpace($_.Current.Name) })
        if ($visibleText.Count -ne 1 -or $visibleText[0].Current.Name -cne 'Вывести список' -or
            -not (Test-SameNode $visibleText[0] $headings[0])) { Stop-Pager 'caption-scope-unavailable' }
        $topline = Get-AncestorByClass $box @('frameTopline')
        if (-not (Test-VisibleControl $topline)) { Stop-Pager 'caption-scope-unavailable' }
        $headingFrame = Get-AncestorByClass $topline @('fullSize', 'IWeb')
        $formFrame = Get-AncestorByClass ($walker.GetParent($container)) @('fullSize', 'IWeb')
        if (-not (Test-VisibleControl $formFrame) -or -not (Test-SameNode $headingFrame $formFrame) -or
            -not (Test-SameNode (Get-AncestorByClass $formFrame @('cloud')) $cloud)) {
            Stop-Pager 'caption-scope-unavailable'
        }
        $identity = @($ownerIdentity + @($headings[0], $box, $topline, $formFrame)) |
            ForEach-Object { $_.GetRuntimeId() -join ',' }
        return [pscustomobject]@{ Identity = $identity -join '/'; EditorValue = $editorValue }
    }
    $targets = @($Nodes | Where-Object { $_.Cached.AutomationId -ceq ($formatId + '_DLB') })
    $pattern = $null
    if ($targets.Count -ne 1 -or -not (Test-VisibleControl $targets[0]) -or -not $targets[0].Current.IsEnabled -or
        $targets[0].Current.ControlType -ne $control::Group -or $targets[0].Current.ClassName -cnotmatch '\bbtn\b' -or
        $targets[0].Current.ClassName -cnotmatch '\bzoomI\b' -or $targets[0].Current.ClassName -cnotmatch '\biDLB\b' -or
        $targets[0].Current.ClassName -match '\bdisabled\b' -or
        -not (Test-SameNode (Get-AncestorById $targets[0] $formatId) $groups[0]) -or
        -not $targets[0].TryGetCurrentPattern($invokePattern, [ref] $pattern)) { Stop-Pager 'format-target-unavailable' }
    $identity = @($ownerIdentity + @($targets[0])) |
        ForEach-Object { $_.GetRuntimeId() -join ',' }
    return [pscustomobject]@{ Pattern = $pattern; Identity = $identity -join '/' }
}

$failure = 'bad-arguments'
try {
    $ownerId = 0
    $dialogOperation = $Direction -cin @('format', 'caption')
    if (-not [int]::TryParse($OwnerPid, [ref] $ownerId) -or $ownerId -le 0 -or
        $Base -cnotin @('Alpha', 'Beta', 'Gamma') -or
        $Form -cnotin @('statuses', 'contracts', 'drivers', 'driver_list', 'fleet', 'nomenclature', 'orders', 'orders_plural') -or
        ($Form -ceq 'nomenclature' -and ($Base -cne 'Alpha' -or -not $dialogOperation)) -or
        (-not $dialogOperation -and $Form -cnotin @('statuses', 'contracts')) -or
        $GridId -cnotmatch '^form\d+_Список$' -or
        $Direction -cnotin @('first', 'next', 'format', 'caption') -or
        ($Direction -ceq 'caption' -and -not $ProbeOnly) -or
        ($dialogOperation -and ($DialogPrefix -cnotmatch '^form\d+$' -or
            $GridId -ceq ($DialogPrefix + '_Список') -or
            $CallerId -cnotmatch '^openedCell_cmd_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$')) -or
        (-not $dialogOperation -and ($DialogPrefix -or $CallerId -or $ProbeOnly)) -or
        $ProfilePath -notmatch '^(?:[a-z]:[\\/]|\\\\[^\\]+\\[^\\]+\\)' -or
        -not (Test-Path -LiteralPath $ProfilePath -PathType Container)) {
        Stop-Pager $failure
    }
    $serviceProfile = [IO.Path]::GetFullPath($ProfilePath).TrimEnd([char[]] '\/')

    $failure = 'owner-unavailable'
    $processes = @(Get-CimInstance Win32_Process -Filter "Name='chrome.exe' OR Name='node.exe' OR ProcessId=$ownerId")
    $owner = @($processes | Where-Object { $_.ProcessId -eq $ownerId -and $_.Name -in @('python.exe', 'pythonw.exe') })
    if ($owner.Count -ne 1 -or -not $owner[0].CreationDate) { Stop-Pager $failure }
    $drivers = @($processes | Where-Object {
        $_.ParentProcessId -eq $ownerId -and $_.Name -eq 'node.exe' -and
        $_.ExecutablePath -match '[\\/]playwright[\\/]driver[\\/]node\.exe$' -and
        $_.CreationDate -and $_.CreationDate -ge $owner[0].CreationDate
    })
    if ($drivers.Count -ne 1) { Stop-Pager $failure }

    $failure = 'browser-unavailable'
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class ContractPagerWindowsArguments
{
    [StructLayout(LayoutKind.Sequential)]
    private struct InputStamp { public uint Size; public uint Tick; }

    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    private static extern bool GetLastInputInfo(ref InputStamp stamp);

    public static uint ReadInputStamp()
    {
        InputStamp stamp = new InputStamp { Size = (uint)Marshal.SizeOf(typeof(InputStamp)) };
        if (!GetLastInputInfo(ref stamp)) throw new InvalidOperationException();
        return stamp.Tick;
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CommandLineToArgvW(string commandLine, out int argc);

    [DllImport("kernel32.dll")]
    private static extern IntPtr LocalFree(IntPtr memory);

    public static string[] Parse(string commandLine)
    {
        int argc;
        var argv = CommandLineToArgvW(commandLine, out argc);
        if (argv == IntPtr.Zero)
            throw new InvalidOperationException();
        try
        {
            var args = new string[argc];
            for (int i = 0; i < argc; i++)
                args[i] = Marshal.PtrToStringUni(Marshal.ReadIntPtr(argv, i * IntPtr.Size));
            return args;
        }
        finally
        {
            LocalFree(argv);
        }
    }
}
'@
    $browsers = @(foreach ($process in $processes) {
        if ($process.Name -ne 'chrome.exe' -or $process.ParentProcessId -ne $drivers[0].ProcessId -or
            -not $process.CreationDate -or $process.CreationDate -lt $drivers[0].CreationDate -or
            -not $process.CommandLine) { continue }
        $arguments = [ContractPagerWindowsArguments]::Parse($process.CommandLine)
        if ($arguments -cnotcontains '--remote-debugging-pipe' -or @($arguments -clike '--type=*').Count) { continue }
        $profileFlags = @($arguments -clike '--user-data-dir=*')
        if ($profileFlags.Count -ne 1) { continue }
        $profileFromFlag = $profileFlags[0].Substring('--user-data-dir='.Length)
        if ($profileFromFlag -notmatch '^(?:[a-z]:[\\/]|\\\\[^\\]+\\[^\\]+\\)') { continue }
        if ([string]::Equals([IO.Path]::GetFullPath($profileFromFlag).TrimEnd([char[]] '\/'),
                $serviceProfile, [StringComparison]::OrdinalIgnoreCase)) { $process }
    })
    if ($browsers.Count -ne 1) { Stop-Pager $failure }

    $failure = 'uia-unavailable'
    Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
    $element = [System.Windows.Automation.AutomationElement]
    $control = [System.Windows.Automation.ControlType]
    $scope = [System.Windows.Automation.TreeScope]
    $all = [System.Windows.Automation.Condition]::TrueCondition
    $property = [System.Windows.Automation.PropertyCondition]
    $valuePattern = [System.Windows.Automation.ValuePattern]::Pattern
    $invokePattern = [System.Windows.Automation.InvokePattern]::Pattern
    $selectionPattern = [System.Windows.Automation.SelectionItemPattern]::Pattern
    $tabCondition = $property::new($element::ControlTypeProperty, $control::TabItem)
    $walker = [System.Windows.Automation.TreeWalker]::RawViewWalker

    $failure = 'document-unavailable'
    $processCondition = $property::new($element::ProcessIdProperty, [int] $browsers[0].ProcessId)
    $windows = @($element::RootElement.FindAll($scope::Children, $processCondition) |
        Where-Object { -not $_.Current.IsOffscreen -and $_.Current.ControlType -eq $control::Window -and
            $_.Current.NativeWindowHandle })
    if ($windows.Count -ne 1) { Stop-Pager $failure }
    $documentCondition = $property::new($element::ControlTypeProperty, $control::Document)
    $url = "https://one-c.example.invalid:8443/$Base/ru"
    function Get-TargetDocuments {
        foreach ($document in $windows[0].FindAll($scope::Descendants, $documentCondition)) {
            $value = $null
            if ($document.TryGetCurrentPattern($valuePattern, [ref] $value) -and
                $value.Current.Value -cin @($url, "$url/")) { $document }
        }
    }
    $documents = @(Get-TargetDocuments)
    if ($documents.Count -ne 1 -or $documents[0].Current.IsOffscreen) { Stop-Pager $failure }

    if ($Direction -ceq 'format') {
        $failure = 'format-tab-unavailable'
        $selectedTab = Get-SelectedBrowserTab $windows[0]
        if (-not $selectedTab) { Stop-Pager $failure }
        $failure = 'format-focus-or-input-changed'
        $serviceHandle = [IntPtr] $windows[0].Current.NativeWindowHandle
        $wasForeground = [ContractPagerWindowsArguments]::GetForegroundWindow() -eq $serviceHandle
        $inputBefore = if ($wasForeground) { [ContractPagerWindowsArguments]::ReadInputStamp() }
    }

    $failure = 'form-unavailable'
    $title = switch -CaseSensitive ($Form) {
        'statuses' { 'Статусы ТС: Автомобили' }
        'contracts' { 'Договоры' }
        'drivers' { 'Водители' }
        'driver_list' { 'Список водителей' }
        'fleet' { 'Автомобили' }
        'nomenclature' { 'Номенклатура' }
        'orders' { 'Заказ-наряд' }
        'orders_plural' { 'Заказ-наряды' }
    }
    $turnTitle = if ($Direction -ceq 'first') { 'В начало' } else { 'Следующая страница' }
    $formCache = [System.Windows.Automation.CacheRequest]::new()
    $formCache.Add($element::IsOffscreenProperty)
    $formCache.Add($element::IsPasswordProperty)
    $formCache.Add($element::AutomationIdProperty)
    $formCache.Add($element::ClassNameProperty)
    $formCache.Add($element::NameProperty)
    $formCache.Add($element::HelpTextProperty)
    $formCache.Add($element::ControlTypeProperty)
    function Get-FormNodes($Document) {
        $formCached = $formCache.Activate()
        try { $Document.FindAll($scope::Descendants, $all) }
        finally { $formCached.Dispose() }
    }
    $nodes = @(Get-FormNodes $documents[0])
    if ($dialogOperation) {
        $failure = 'format-target-unavailable'
        $target = Get-NativeFormatTarget $nodes $title
        $currentDocuments = @(Get-TargetDocuments)
        if ($currentDocuments.Count -ne 1 -or $currentDocuments[0].Current.IsOffscreen -or
            -not (Test-SameNode $currentDocuments[0] $documents[0])) { Stop-Pager 'format-target-changed' }
        $currentTarget = Get-NativeFormatTarget @(Get-FormNodes $currentDocuments[0]) $title
        if ($target.Identity -cne $currentTarget.Identity) { Stop-Pager 'format-target-changed' }
        if ($Direction -ceq 'caption' -and $ProbeOnly) {
            # This read-only receipt relies on the same visible 1C document and
            # target, not Chrome's selected TabItem. The caller also rechecks
            # the reserved DOM before accepting the receipt.
            if ($target.EditorValue -cne $currentTarget.EditorValue) { Stop-Pager 'format-target-changed' }
            [Console]::WriteLine('ready')
            exit 0
        }
        if ($Direction -cne 'format') { Stop-Pager 'bad-arguments' }
        if ((Get-SelectedBrowserTab $windows[0]) -cne $selectedTab) { Stop-Pager 'format-tab-unavailable' }
        $foreground = [ContractPagerWindowsArguments]::GetForegroundWindow() -eq $serviceHandle
        if ($foreground -ne $wasForeground -or ($foreground -and
            [ContractPagerWindowsArguments]::ReadInputStamp() -ne $inputBefore)) {
            Stop-Pager 'format-focus-or-input-changed'
        }
        if ($ProbeOnly) {
            [Console]::WriteLine('ready')
            exit 0
        }
        $failure = 'format-invoke-unconfirmed'
        $currentTarget.Pattern.Invoke()
        if (-not $wasForeground -and [ContractPagerWindowsArguments]::GetForegroundWindow() -eq $serviceHandle) {
            Stop-Pager 'foreground-changed'
        }
        if ((Get-SelectedBrowserTab $windows[0]) -cne $selectedTab) { Stop-Pager 'browser-tab-changed' }
        [Console]::WriteLine('invoked')
        exit 0
    }
    $grids = [Collections.Generic.List[object]]::new()
    $turns = [Collections.Generic.List[object]]::new()
    $titleFound = $false
    $headerCount = 0
    $headerMatches = $false
    foreach ($node in $nodes) {
        $info = $node.Cached
        if ($info.IsOffscreen) { continue }
        if ($info.IsPassword -or $info.ControlType -eq $control::Window -or
            $info.AutomationId -match '^(modalSurface|authWindow)' -or
            $info.AutomationId -match '^form\d+_(DocumentTypeElement_i0|TextDocument|Номер_i0)$' -or
            ($info.ControlType -eq $control::Button -and
                $info.Name -match '^(Записать(?: и закрыть)?|Провести(?: и закрыть)?|Сохранить)(?:\s*\(.*\))?$')) {
            Stop-Pager $failure
        }
        if ($info.Name -ceq $title) { $titleFound = $true }
        if ($info.AutomationId -match '^VW_page\d+headerTopLine_title$') {
            $headerCount += 1
            $headerMatches = $info.Name -ceq $title
        }
        if ($info.ClassName -match '^gridBody\b') { $grids.Add($node) }
        if ($info.ClassName -match '^turn\b' -and $info.HelpText -ceq $turnTitle) { $turns.Add($node) }
    }
    if (-not $titleFound -or $grids.Count -ne 1 -or
        ($headerCount -gt 0 -and ($headerCount -ne 1 -or -not $headerMatches))) {
        Stop-Pager $failure
    }
    $grid = $grids[0]
    for ($hop = 0; $grid -and $hop -lt 12 -and $grid.Current.AutomationId -cne $GridId; $hop++) {
        if ($grid.Current.ControlType -eq $control::Document) { break }
        $grid = $walker.GetParent($grid)
    }
    if (-not $grid -or $grid.Current.AutomationId -cne $GridId -or $grid.Current.IsOffscreen) {
        Stop-Pager $failure
    }

    $failure = 'control-unavailable'
    if ($turns.Count -ne 1) { Stop-Pager $failure }
    $turn = $turns[0]
    $baseline = Get-GridStart $grids[0]
    $pattern = $null
    $current = $turn.Current
    if (-not $baseline -or $current.IsOffscreen -or -not $current.IsEnabled -or
        $current.BoundingRectangle.IsEmpty -or $current.ClassName -notmatch '^turn\b' -or
        $current.ClassName -match '\bdisabled\b' -or $current.HelpText -cne $turnTitle -or
        -not $turn.TryGetCurrentPattern($invokePattern, [ref] $pattern)) {
        Stop-Pager $failure
    }

    $failure = 'turn-unconfirmed'
    $selectedTab = Get-SelectedBrowserTab $windows[0]
    if (-not $selectedTab) { Stop-Pager 'browser-tab-changed' }
    $serviceHandle = [IntPtr] $windows[0].Current.NativeWindowHandle
    $wasForeground = [ContractPagerWindowsArguments]::GetForegroundWindow() -eq $serviceHandle
    $pattern.Invoke()
    $elapsed = [Diagnostics.Stopwatch]::StartNew()
    do {
        Start-Sleep -Milliseconds 80
        if (-not $wasForeground -and [ContractPagerWindowsArguments]::GetForegroundWindow() -eq $serviceHandle) {
            Stop-Pager 'foreground-changed'
        }
        $after = Get-GridStart $grids[0]
        if ($after -and $after -cne $baseline) {
            if ((Get-SelectedBrowserTab $windows[0]) -cne $selectedTab) { Stop-Pager 'browser-tab-changed' }
            [Console]::WriteLine('invoked')
            exit 0
        }
    } while ($elapsed.ElapsedMilliseconds -lt 4000)
    Stop-Pager $failure
} catch {
    Stop-Pager $failure
}
