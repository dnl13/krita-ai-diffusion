# Sampler Preset & Style Workflow Update

This changelog documents the sampler-selection, preset-persistence, and style-management work introduced in the current branch. The update moves away from a single static sampler configuration toward separate quality and performance settings with live server-driven sampler and scheduler selection.

---

## Architectural Summary

### 1. Core style and preset handling

- Split the previous monolithic sampler configuration into dedicated quality and performance settings:
  - `quality_sampler`, `quality_scheduler`, `quality_steps`, `quality_cfg`, `quality_loras`
  - `performance_sampler`, `performance_scheduler`, `performance_steps`, `performance_cfg`, `performance_loras`
- Added backward-compatible loading for older style files so legacy sampler data is mapped into the new structure.
- Hardened style initialization and attribute mutation to avoid crashes during early construction and reloads.
- Updated workflow generation to use the active mode-specific sampler, scheduler, CFG strength, and LoRA list when preparing requests.
- Reworked sampler preset persistence so custom presets are written to the user preset file while built-in presets remain protected.

### 2. UI and preset management

- Replaced the static sampler info display in `SamplerWidget` with editable sampler and scheduler dropdowns populated from the connected ComfyUI server.
- Added dirty-state tracking so unsaved sampler changes are visually indicated and can be persisted explicitly.
- Introduced a “Test Combinations” action that can enqueue sampler/scheduler combinations and collect their results.
- Hooked the presets UI into backend model updates so sampler and scheduler options are refreshed as soon as the client exposes them.
- Extended generation history to display the selected scheduler alongside the sampler.

### 3. Settings and widget usability improvements

- The settings dialog now prompts before closing if the currently selected style has unsaved changes.
- `SliderSetting` now supports configurable precision and step sizes, with value emission happening on release for smoother editing.
- `TextSetting` now trims surrounding whitespace on edit completion to avoid duplicate or accidental entries.
- `SignalBlocker` now accepts multiple widgets in a single context manager, which simplifies temporary UI updates safely.
- Style selection now prefers reloaded style instances after save/reload cycles, avoiding stale references in the UI.

### 4. Tests and compatibility

- Added regression coverage for default-style creation and slider-setting value emission.

---

## Technical Flow Overview

```
[ ComfyUI Node Options ]
            │
            ▼
┌──────────────────────────────┐
│  StylePresets / SamplerWidget │
│  refreshes sampler options   │
└────────────┬─────────────────┘
             │
             ▼
┌──────────────────────────────┐
│  UI selects sampler/scheduler│
│  and edits quality/live mode │
└────────────┬─────────────────┘
             │
             ▼
┌──────────────────────────────┐
│  Workflow generation uses    │
│  mode-specific sampler data │
└──────────────────────────────┘
```
