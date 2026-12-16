$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$utf8 = New-Object System.Text.UTF8Encoding($false)
$reader = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8)
$writer = New-Object System.IO.StreamWriter([Console]::OpenStandardOutput(), $utf8)
$writer.AutoFlush = $true
$elements = @{}

function Reply($obj) {
  $writer.WriteLine(($obj | ConvertTo-Json -Depth 12 -Compress))
}

function Get-RuntimeId($el) {
  $rid = $el.GetRuntimeId()
  if ($null -eq $rid -or $rid.Count -eq 0) { return $null }
  return ($rid -join '/')
}

function Get-PatternNames($el) {
  $names = New-Object System.Collections.ArrayList
  foreach ($p in $el.GetSupportedPatterns()) {
    $n = $p.ProgrammaticName -replace 'PatternIdentifiers\.', ''
    $n = $n -replace 'Pattern$', ''
    [void]$names.Add($n)
  }
  return $names
}

function Get-Actions($names) {
  $acts = New-Object System.Collections.ArrayList
  foreach ($n in $names) {
    switch ($n) {
      'Invoke' { [void]$acts.Add('Invoke.Invoke') }
      'Toggle' { [void]$acts.Add('Toggle.Toggle') }
      'Value' { [void]$acts.Add('Value.SetValue') }
      'ExpandCollapse' { [void]$acts.Add('ExpandCollapse.Expand'); [void]$acts.Add('ExpandCollapse.Collapse') }
      'SelectionItem' {
        [void]$acts.Add('SelectionItem.Select'); [void]$acts.Add('SelectionItem.AddToSelection')
        [void]$acts.Add('SelectionItem.RemoveFromSelection')
      }
      'Scroll' { [void]$acts.Add('Scroll.SetScrollPercent'); [void]$acts.Add('Scroll.Scroll') }
      'RangeValue' { [void]$acts.Add('RangeValue.SetValue') }
      'Window' { [void]$acts.Add('Window.SetWindowVisualState'); [void]$acts.Add('Window.Close') }
      'Transform' { [void]$acts.Add('Transform.Move'); [void]$acts.Add('Transform.Resize'); [void]$acts.Add('Transform.Rotate') }
    }
  }
  return $acts
}

function Get-Element($hwnd, $elementId) {
  $key = "$hwnd|$elementId"
  if ($elements.ContainsKey($key)) { return $elements[$key] }
  $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][long]$hwnd)
  if ($null -eq $root) { throw 'WINDOW_NOT_FOUND: The window is no longer available' }
  $parts = @()
  foreach ($part in ($elementId -split '/')) {
    if ($part -match '^-?\d+$') { $parts += [int]$part } else { $parts += $part }
  }
  $condition = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::RuntimeIdProperty, [int[]]$parts)
  $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Subtree, $condition)
  if ($null -eq $el) { throw 'STALE_SNAPSHOT: The element is not in the current accessibility snapshot' }
  $elements[$key] = $el
  return $el
}

function Get-Pattern($el, $patternType) {
  $pattern = $null
  if (-not $el.TryGetCurrentPattern($patternType, [ref]$pattern)) {
    throw "UNSUPPORTED: The element does not support $patternType"
  }
  return $pattern
}

function Get-BoundsArray($el) {
  $r = $el.Current.BoundingRectangle
  if ($r.IsEmpty) { return @(0, 0, 0, 0) }
  return @([int]$r.Left, [int]$r.Top, [int]$r.Width, [int]$r.Height)
}

function Get-Tree($hwnd, [int]$maxElements, [int]$maxDepth) {
  $prefix = "$hwnd|"
  foreach ($k in @($elements.Keys)) { if ($k.StartsWith($prefix)) { $elements.Remove($k) } }
  $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr][long]$hwnd)
  if ($null -eq $root) { throw 'WINDOW_NOT_FOUND: The window is no longer available' }
  $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
  $lines = New-Object System.Collections.ArrayList
  $stack = New-Object System.Collections.Stack
  $stack.Push(@{ el = $root; depth = 0; indent = ''; index = 0 })
  $count = 0
  $truncated = $false
  while ($stack.Count -gt 0) {
    if ($count -ge $maxElements) { $truncated = $true; break }
    $item = $stack.Pop()
    $el = $item.el; $depth = [int]$item.depth; $indent = [string]$item.indent; $index = [int]$item.index
    $rid = Get-RuntimeId $el
    if ($null -eq $rid) { $rid = "x$index" }
    $cur = $el.Current
    $type = ($cur.ControlType.ProgrammaticName -replace 'ControlType\.', '')
    $name = [string]$cur.Name
    if ($name.Length -gt 200) { $name = $name.Substring(0, 200) + '...' }
    $name = $name -replace "[\r\n]+", ' '
    $aid = [string]$cur.AutomationId
    $cls = [string]$cur.ClassName
    $b = Get-BoundsArray $el
    $names = Get-PatternNames $el
    $acts = Get-Actions $names
    $parts = @("$indent$rid [$type]")
    if ($name) { $parts += ('"' + $name + '"') }
    if ($aid) { $parts += "id=$aid" }
    if ($cls) { $parts += "class=$cls" }
    $parts += ("bounds=" + ($b -join ','))
    if (-not $cur.IsEnabled) { $parts += 'disabled' }
    if ($cur.IsOffscreen) { $parts += 'offscreen' }
    if ($acts.Count -gt 0) { $parts += ("actions=" + ($acts -join ',')) }
    [void]$lines.Add(($parts -join ' '))
    $elements["$hwnd|$rid"] = $el
    $count++
    if ($depth -lt $maxDepth) {
      $children = New-Object System.Collections.ArrayList
      $child = $walker.GetFirstChild($el)
      while ($null -ne $child) { [void]$children.Add($child); $child = $walker.GetNextSibling($child) }
      for ($i = $children.Count - 1; $i -ge 0; $i--) {
        $stack.Push(@{ el = $children[$i]; depth = $depth + 1; indent = ($indent + '  '); index = $i })
      }
    }
  }
  if ($count -ge $maxElements -and $stack.Count -gt 0) { $truncated = $true }
  return @{ ok = $true; text = ($lines -join "`n"); count = $count; truncated = $truncated }
}

function Invoke-Default($el) {
  $pattern = $null
  if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) {
    $pattern.Invoke(); return @{ ok = $true; dispatched = $true; action = 'Invoke.Invoke' }
  }
  if ($el.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pattern)) {
    $pattern.Toggle(); return @{ ok = $true; dispatched = $true; action = 'Toggle.Toggle' }
  }
  if ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) {
    $pattern.Select(); return @{ ok = $true; dispatched = $true; action = 'SelectionItem.Select' }
  }
  if ($el.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$pattern)) {
    if ($pattern.Current.ExpandCollapseState -eq [System.Windows.Automation.ExpandCollapseState]::Collapsed) {
      $pattern.Expand(); return @{ ok = $true; dispatched = $true; action = 'ExpandCollapse.Expand' }
    }
    $pattern.Collapse(); return @{ ok = $true; dispatched = $true; action = 'ExpandCollapse.Collapse' }
  }
  return @{ ok = $true; dispatched = $false }
}

function Invoke-PerformAction($el, $action, $argument) {
  $parts = $action -split '\.', 2
  if ($parts.Count -ne 2) { throw "INVALID_ARGUMENT: action must be Pattern.Operation, got $action" }
  $pat = $parts[0]; $op = $parts[1]
  switch ($pat) {
    'Invoke' { $p = Get-Pattern $el ([System.Windows.Automation.InvokePattern]::Pattern); $p.Invoke() }
    'Toggle' { $p = Get-Pattern $el ([System.Windows.Automation.TogglePattern]::Pattern); $p.Toggle() }
    'Value' {
      if ($op -ne 'SetValue') { throw "UNSUPPORTED: $action" }
      $p = Get-Pattern $el ([System.Windows.Automation.ValuePattern]::Pattern)
      if ($null -eq $argument) { throw 'INVALID_ARGUMENT: Value.SetValue needs a value' }
      if ($argument -is [string]) { $p.SetValue($argument) } else { $p.SetValue(($argument | ConvertTo-Json -Compress -Depth 6)) }
    }
    'ExpandCollapse' {
      $p = Get-Pattern $el ([System.Windows.Automation.ExpandCollapsePattern]::Pattern)
      if ($op -eq 'Expand') { $p.Expand() } elseif ($op -eq 'Collapse') { $p.Collapse() } else { throw "UNSUPPORTED: $action" }
    }
    'SelectionItem' {
      $p = Get-Pattern $el ([System.Windows.Automation.SelectionItemPattern]::Pattern)
      if ($op -eq 'Select') { $p.Select() } elseif ($op -eq 'AddToSelection') { $p.AddToSelection() }
      elseif ($op -eq 'RemoveFromSelection') { $p.RemoveFromSelection() } else { throw "UNSUPPORTED: $action" }
    }
    'Scroll' {
      $p = Get-Pattern $el ([System.Windows.Automation.ScrollPattern]::Pattern)
      if ($op -eq 'Scroll') {
        $p.Scroll([System.Windows.Automation.ScrollAmount]$argument.horizontalAmount,
                  [System.Windows.Automation.ScrollAmount]$argument.verticalAmount)
      } elseif ($op -eq 'SetScrollPercent') {
        $h = if ($null -ne $argument.horizontalPercent) { [double]$argument.horizontalPercent } else { -1.0 }
        $v = if ($null -ne $argument.verticalPercent) { [double]$argument.verticalPercent } else { -1.0 }
        $p.SetScrollPercent($h, $v)
      } else { throw "UNSUPPORTED: $action" }
    }
    'RangeValue' {
      $p = Get-Pattern $el ([System.Windows.Automation.RangeValuePattern]::Pattern)
      if ($op -ne 'SetValue') { throw "UNSUPPORTED: $action" }
      $p.SetValue([double]$argument)
    }
    'Window' {
      $p = Get-Pattern $el ([System.Windows.Automation.WindowPattern]::Pattern)
      if ($op -eq 'Close') { $p.Close() }
      elseif ($op -eq 'SetWindowVisualState') { $p.SetWindowVisualState([System.Windows.Automation.WindowVisualState]$argument) }
      else { throw "UNSUPPORTED: $action" }
    }
    'Transform' {
      $p = Get-Pattern $el ([System.Windows.Automation.TransformPattern]::Pattern)
      if ($op -eq 'Move') { $p.Move([double]$argument.x, [double]$argument.y) }
      elseif ($op -eq 'Resize') { $p.Resize([double]$argument.width, [double]$argument.height) }
      elseif ($op -eq 'Rotate') { $p.Rotate([double]$argument) }
      else { throw "UNSUPPORTED: $action" }
    }
    default { throw "UNSUPPORTED: $action" }
  }
  return @{ ok = $true; dispatched = $true; action = $action }
}

while ($true) {
  $line = $reader.ReadLine()
  if ($null -eq $line) { break }
  if (-not $line.Trim()) { continue }
  try {
    $req = $line | ConvertFrom-Json
    $op = [string]$req.op
    $hwnd = [long]$req.hwnd
    switch ($op) {
      'tree' {
        $maxElements = 2000; $maxDepth = 25
        if ($null -ne $req.maxElements) { $maxElements = [Math]::Min(10000, [Math]::Max(1, [int]$req.maxElements)) }
        if ($null -ne $req.maxDepth) { $maxDepth = [Math]::Min(100, [Math]::Max(1, [int]$req.maxDepth)) }
        Reply (Get-Tree $hwnd $maxElements $maxDepth)
      }
      'actions' {
        $el = Get-Element $hwnd ([string]$req.elementId)
        $names = Get-PatternNames $el
        $acts = Get-Actions $names
        Reply @{ ok = $true; actions = @($acts); patterns = @($names) }
      }
      'info' {
        $el = Get-Element $hwnd ([string]$req.elementId)
        $cur = $el.Current
        $names = Get-PatternNames $el
        $acts = Get-Actions $names
        Reply @{
          ok = $true; bounds = @(Get-BoundsArray $el); name = [string]$cur.Name
          type = ($cur.ControlType.ProgrammaticName -replace 'ControlType\.', '')
          enabled = [bool]$cur.IsEnabled; offscreen = [bool]$cur.IsOffscreen
          actions = @($acts); patterns = @($names)
        }
      }
      'invoke' {
        $el = Get-Element $hwnd ([string]$req.elementId)
        Reply (Invoke-Default $el)
      }
      'set_value' {
        $el = Get-Element $hwnd ([string]$req.elementId)
        $p = Get-Pattern $el ([System.Windows.Automation.ValuePattern]::Pattern)
        $value = $req.value
        if ($null -eq $value) { $text = '' } elseif ($value -is [string]) { $text = $value }
        else { $text = ($value | ConvertTo-Json -Compress -Depth 6) }
        $p.SetValue($text)
        Reply @{ ok = $true; dispatched = $true }
      }
      'perform_action' {
        $el = Get-Element $hwnd ([string]$req.elementId)
        Reply (Invoke-PerformAction $el ([string]$req.action) $req.argument)
      }
      'select_text' {
        $el = Get-Element $hwnd ([string]$req.elementId)
        $p = Get-Pattern $el ([System.Windows.Automation.TextPattern]::Pattern)
        $range = $p.DocumentRange.FindText([string]$req.text, $false, $false)
        if ($null -eq $range) { throw 'ELEMENT_NOT_FOUND: The text was not found in the element' }
        $selectionType = 'text'
        if ($req.options -and $req.options.selectionType) { $selectionType = [string]$req.options.selectionType }
        $range.Select()
        if ($selectionType -eq 'cursor_before') { $range.MoveEndpointByRange(
          [System.Windows.Automation.TextPatternRangeEndpoint]::End,
          $range, [System.Windows.Automation.TextPatternRangeEndpoint]::Start) }
        elseif ($selectionType -eq 'cursor_after') { $range.MoveEndpointByRange(
          [System.Windows.Automation.TextPatternRangeEndpoint]::Start,
          $range, [System.Windows.Automation.TextPatternRangeEndpoint]::End) }
        Reply @{ ok = $true; dispatched = $true }
      }
      default { throw "INVALID_ARGUMENT: unknown UI Automation operation $op" }
    }
  } catch {
    $msg = $_.Exception.Message
    if ($msg -notmatch '^[A-Z][A-Z_]+:') { $msg = 'UIA_ERROR: ' + $msg }
    Reply @{ ok = $false; error = $msg }
  }
}
