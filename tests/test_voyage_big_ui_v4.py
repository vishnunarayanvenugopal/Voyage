"""Tests for VOYAGE v4 Team Control Center UI + smoothness master plan."""
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

HTML_PATH = Path('director/static/index.html')
NODE = '/usr/local/bin/node'


def _html():
    return HTML_PATH.read_text(encoding='utf-8')


def _node_bin():
    return NODE if Path(NODE).exists() else (shutil.which('node') or 'node')


def _func(html, name):
    """Extract a top-level JS function body (supports function/window.fn=)."""
    m = re.search(rf'function {re.escape(name)}\([^)]*\)\{{[\s\S]*?\n\}}', html)
    assert m, f'{name} not found'
    return m.group(0)


def _header(html):
    m = re.search(r'<header[^>]*>(.*?)</header>', html, re.DOTALL)
    assert m, 'header missing'
    return m.group(1)


def _extract_script(html):
    m = re.search(r'<script>(.*?)</script>', html, re.DOTALL)
    assert m, 'inline script missing'
    return m.group(1)


class TestV4Header:
    def test_single_row_command_header_ids(self):
        h = _header(_html())
        for dom_id in ('project-select', 'live-status-pill', 'monitor-pill',
                       'monitor-sweep', 'topology-page-btn', 'panel-toggle',
                       'threads-toggle', 'theme', 'cmdk-btn'):
            assert f'id="{dom_id}"' in h, f'{dom_id} missing from header'
        assert 'class="brand-orb"' in h

    def test_header_control_order(self):
        h = _header(_html())
        order = ['project-select', 'live-status-pill', 'monitor-sweep',
                 'topology-page-btn', 'panel-toggle', 'theme', 'cmdk-btn']
        positions = [h.find(f'id="{i}"') for i in order]
        assert all(p >= 0 for p in positions)
        assert positions == sorted(positions)

    def test_program_sub_is_visually_hidden_noise_free(self):
        h = _header(_html())
        m = re.search(r'<span[^>]*id="program-sub"[^>]*>', h)
        assert m and 'hidden' in m.group(0)
        assert '☰ Chats' not in h  # compact icon-only chats toggle

    def test_single_row_header_css(self):
        html = _html()
        assert 'header{gap:9px;padding:9px 16px;min-height:52px' in html
        assert 'white-space:nowrap;overflow-x:auto' in html
        assert '.brand-orb{' in html
        assert '.cmdk-btn{' in html

    def test_header_controls_wired(self):
        html = _html()
        assert "onclick=\"window.location.href='/?view=topology'\"" in html
        assert 'id="monitor-sweep"' in html
        assert 'id="cmdk-btn" onclick="openPalette()"' in html
        assert "document.title=`VOYAGE · ${prog.name||'Team Control Center'}`" in html

    def test_pinned_topology_adjacency_preserved(self):
        html = _html()
        mspos = html.find('id="monitor-sweep"')
        tppos = html.find('id="topology-page-btn"')
        assert 0 <= mspos < tppos and (tppos - mspos) < 300


class TestV4LaneAccordion:
    def test_stage_pipeline_exact_six_stages(self):
        html = _html()
        assert "const stages=['Plan','Code','Verify','PR/CI','Handoff','Done'];" in html
        fn = _func(html, 'computeStage')
        for s in ('Plan', 'Code', 'Verify', 'PR/CI', 'Handoff', 'Done'):
            assert s in fn
        assert 'states,stages' in fn

    def test_stage_bar_labels_in_lane(self):
        html = _html()
        crew = _extract_crew(html)
        assert 'stage.stages[i]' in crew
        assert 'stage-name' in crew and 'stage-bar' in crew
        assert '.stage-step.done .stage-bar{background:var(--good)' in html
        assert '.stage-step.active .stage-bar{background:var(--accent)' in html

    def test_accordion_transition_css(self):
        html = _html()
        assert '.lane-body{display:grid;grid-template-rows:0fr;opacity:0;transition:grid-template-rows' in html
        assert '.lane-card.open .lane-body{grid-template-rows:1fr;opacity:1}' in html
        assert '.lane-card.open .lane-toggle{transform:rotate(90deg)}' in html

    def test_accordion_state_and_toggle(self):
        html = _html()
        assert 'const OPEN_LANES=new Set();' in html
        assert 'window.toggleLane=(rid,btn)=>' in html
        fn = html[html.find('window.toggleLane='):html.find('window.toggleLane=') + 700]
        assert 'classList.toggle(\'open\')' in fn
        assert 'OPEN_LANES.add(rid)' in fn and 'OPEN_LANES.delete(rid)' in fn
        assert "setAttribute('aria-expanded'" in fn
        assert "setAttribute('aria-hidden'" in fn

    def test_hop_counter_helper(self):
        html = _html()
        fn = _func(html, '_runHops')
        for k in ('hop_count', 'continuation_hops', 'auto_hops', 'kick_count',
                  'wave_index', 'segment_index'):
            assert k in fn
        crew = _extract_crew(html)
        assert 'lane-hop' in crew and '↻ hop ${hops}' in crew

    def test_live_elapsed_timer_1s(self):
        html = _html()
        assert 'setInterval(updateElapsedTimers, 1000);' in html
        assert 'lane-elapsed' in _extract_crew(html)
        fn = _func(html, 'updateElapsedTimers')
        assert 'fmtElapsed(s)' in fn
        assert '_startEpoch(a.started_at)' in _extract_crew(html)
        assert 'data-started-at="${_startEpoch(a.started_at)}"' in html

    def test_first_lane_auto_expanded_and_chevron_visible(self):
        html = _html()
        crew = _extract_crew(html)
        assert 'if(!_LANES_INIT){OPEN_LANES.add(AGENTS[0].run_id);_LANES_INIT=true;}' in crew
        assert 'aria-label="Expand run details" onclick="toggleLane' in crew
        assert 'width:20px;height:20px;display:inline-flex' in html

    def test_lane_controls_and_log_drawer(self):
        crew = _extract_crew(_html())
        for needle in ("id=\"lane-steer-", "id=\"lane-rekick-",
                       "id=\"lane-switch-runner-", "id=\"btn-wave-",
                       "+ Next Wave", ">Steer<", ">Re-kick<",
                       ">Switch Runner<", "id=\"task-log-drawer-",
                       "toggleTaskLogs", "log-terminal", "data-task-term"):
            assert needle in crew, f'{needle} missing from lane markup'
        assert "toggleLaneSteer('${rid}')" in crew
        assert "showWaveForm('${tid}')" in crew

    def test_inline_steer_flow(self):
        html = _html()
        assert 'window.toggleLaneSteer=' in html
        assert 'window.sendLaneSteer=async' in html
        fn = html[html.find('window.sendLaneSteer='):html.find('window.sendLaneSteer=') + 700]
        assert '/steer' in fn and 'message:msg' in fn
        assert 'lane-steer-row' in _extract_crew(html)

    def test_inline_runner_picker_flow(self):
        html = _html()
        crew = _extract_crew(html)
        assert 'window.toggleLaneRunner=' in html
        assert 'window.sendLaneRunner=async' in html
        assert 'lane-runner-row-' in crew and 'lane-runner-select-' in crew
        assert "toggleLaneRunner('${rid}')" in crew
        fn = html[html.find('window.sendLaneRunner='):html.find('window.sendLaneRunner=') + 700]
        assert '/reroute' in fn and 'runner:chosen' in fn

    def test_log_drawer_lookup_includes_lane_card(self):
        html = _html()
        assert "btn.closest('.lane-card,.task-card,.acard')" in html

    def test_load_crew_strip_buttons_all_have_onclick(self):
        crew = _extract_crew(_html())
        buttons = re.findall(r'<button[^>]*>', crew)
        assert buttons
        for b in buttons:
            assert 'onclick=' in b, f'button without onclick: {b}'

    def test_crew_signature_cache_avoids_dom_churn(self):
        html = _html()
        assert '_CREW_SIG' in _extract_crew(html) or '_CREW_SIG' in html
        assert '_BOTTLENECK_SIG' in html
        assert 'if(sig===_CREW_SIG&&lanes.querySelector' in html

    def test_crew_strip_pinned_dom_and_css(self):
        html = _html()
        for needle in ('id="crew-strip"', 'id="active-lanes"', 'id="stuck-cards"',
                       'id="bottleneck-strip"', 'aria-label="Live crew activity"'):
            assert needle in html
        for css in ('.crew-strip{', '.lane-card{', '.stage-pipeline{',
                    '.stage-step{', '.stuck-card{', '.bottleneck-strip{'):
            assert css in html

    def test_stuck_cards_keep_controls_and_alert(self):
        html = _html()
        stuck = _func(html, 'renderStuckCards')
        assert 'role="alert"' in stuck
        assert 'MON_STATUS.runner_cooldowns' in stuck
        for needle in ('btn-steer-', 'btn-rekick-', 'btn-switch-runner-', 'btn-reap-'):
            assert needle in stuck

    def test_bottleneck_strip_no_object_object_or_raw_decimals(self):
        html = _html()
        start = html.find('async function renderBottleneckStrip()')
        bott = html[start:html.find('window.showWaveForm=', start)]
        assert 'Math.round(Number(bm.wait_s||0))' in bott
        assert "typeof cnt==='object'" in bott
        assert 'cnt.total' in bott
        assert '[object Object]' not in html


def _extract_crew(html):
    m = re.search(r'async function loadCrewStrip\(\).*?async function', html, re.DOTALL)
    assert m, 'loadCrewStrip not found'
    return m.group(0)


class TestV4TrainTab:
    def test_train_tab_dom_and_tabs(self):
        html = _html()
        assert 'data-tab="train"' in html
        assert 'id="tab-train"' in html
        assert "'train'" in html

    def test_train_endpoint_and_fallback(self):
        html = _html()
        fn = _func(html, 'loadTrainTab')
        assert '/api/train/status' in fn
        assert 'scopedUrl' in fn
        render = _func(html, 'renderTrainTab')
        assert 'train-fallback' in render
        assert 'Release train is warming up' in render
        assert '/api/train/status' in render
        assert '.train-fallback{' in html

    def test_train_normalizer_handles_shapes(self):
        html = _html()
        fn = _func(html, 'normalizeTrainBatches')
        for key in ('batches', 'trains', 'queue', 'train'):
            assert key in fn
        assert 'Array.isArray(d)' in fn
        assert 'batch_no' in fn
        assert 'Array.isArray(d.trains)' in fn and 'd.current' in fn

    def test_train_real_status_shape_supported(self):
        html = _html()
        fn = _func(html, 'normalizeTrainBatches')
        assert 'train_id' in fn and 'verifications' in fn and 'leftover' in fn
        render = _func(html, 'renderTrainTab')
        assert 'Array.isArray(slots)' in render
        assert 'used_units' in render and 'capacity_units' in render

    def test_train_batches_visual_strip(self):
        html = _html()
        render = _func(html, 'renderTrainTab')
        for needle in ('train-batch', 'train-status', 'train-items', 'train-item',
                       'train-checks', 'train-check', 'train-slots', 'train-bar',
                       'deploying', 'queued'):
            assert needle in render or needle in html
        assert '.train-batch.st-good{' in html
        assert '.train-status.active{' in html
        assert '.train-bar>span{' in html

    def test_train_scoped_locks_one_click_release(self):
        html = _html()
        render = _func(html, 'renderTrainTab')
        assert 'Active scoped locks' in render
        assert 'lock-row' in render and 'lock-kind' in render
        assert "releaseLock('${escAttr(l.resource_key)}','${escAttr(l.owner_person_id)}')" in render
        assert '.lock-row{' in html and '.lock-kind{' in html

    def test_train_crew_parallel_lanes(self):
        html = _html()
        render = _func(html, 'renderTrainTab')
        assert 'Crew parallel lanes' in render
        assert 'crew-parallel' in render and 'crew-parallel-row' in render
        assert 'computeStage(run)' in render
        assert '.crew-parallel-row{' in html

    def test_train_wired_into_refresh_and_tab_switch(self):
        html = _html()
        ref = _func(html, 'refreshPanel')
        assert 'loadTrainTab()' in ref
        sw = _func(html, 'switchTab')
        assert "name==='train'" in sw and 'loadTrainTab()' in sw
        assert "const TAB_NAMES=['tracks','agents','handoffs','assign','cost','train','memory','topology'];" in html
        assert "if(t&&!t.hidden)loadTrainTab();" in html


class TestV4MemoryTab:
    def test_memory_tab_dom(self):
        html = _html()
        assert 'data-tab="memory"' in html
        assert 'id="tab-memory"' in html

    def test_memory_endpoint_and_graceful_fallback(self):
        html = _html()
        fn = _func(html, 'loadMemoryTab')
        assert '/api/memory' in fn
        render = _func(html, 'renderMemoryTab')
        assert 'memory-fallback' in render
        assert 'Memory store not live yet' in render
        assert '.memory-fallback{' in html
        norm = _func(html, 'normalizeMemoryItems')
        assert 'd.items' in norm and 'd.memory' in norm and 'd.memories' in norm
        assert 'd.chunks' in norm  # live /api/memory returns {ok, chunks}

    def test_decisions_ledger_and_direction_composer(self):
        html = _html()
        fn = _func(html, 'loadMemoryTab')
        assert '/api/decisions' in fn
        render = _func(html, 'renderMemoryTab')
        assert 'Set direction' in render
        assert 'id="mem-topic"' in render and 'id="mem-decision"' in render
        assert 'id="mem-save-direction"' in render
        assert 'Decisions ledger' in render and 'mem-decision' in render
        assert 'resolveDecision' in render and '/api/decisions/resolve' in html
        assert 'topic,decision,actor' in html or 'topic, decision' in html
        assert 'id="direction-modal"' in html
        assert 'id="dir-topic"' in html and 'id="dir-decision"' in html

    def test_context_search_over_chunks(self):
        html = _html()
        fn = _func(html, 'searchMemory')
        assert '/api/context/search' in fn
        assert 'encodeURIComponent(q)' in fn
        assert 'r.chunks' in fn
        render = _func(html, 'renderMemoryTab')
        assert 'id="memory-search-input"' in render
        assert 'id="memory-search-results"' in render
        assert 'context_chunks' in render
        assert 'mem-chunk' in fn and '.mem-chunk{' in html

    def test_sync_and_wiring(self):
        html = _html()
        assert '/api/context/sync' in html
        assert 'syncContext' in _func(html, 'renderMemoryTab')
        ref = _func(html, 'refreshPanel')
        assert 'loadMemoryTab()' in ref
        sw = _func(html, 'switchTab')
        assert "name==='memory'" in sw and 'loadMemoryTab()' in sw

    def test_memory_inputs_preserved_across_poll(self):
        render = _func(_html(), 'renderMemoryTab')
        assert 'prevQ' in render and 'prevTopic' in render and 'prevDec' in render


class TestV4ChatAndRichRendering:
    def test_smooth_auto_scroll(self):
        html = _html()
        assert '.stream{scroll-behavior:smooth' in html
        assert 'function scrollStreamBottom(smooth=true,force=false)' in html
        assert "behavior:smooth?'smooth':'auto'" in html
        assert '_STREAM_PIN' in html
        render = _func(html, 'renderStream')
        assert 'scrollStreamBottom(true)' in render
        send = html[html.find('async function sendChat()'):html.find('window.autoDispatch=')]
        assert 'scrollStreamBottom(true,true)' in send
        waiting = _func(html, '_showWaiting')
        assert 'scrollStreamBottom(true)' in waiting

    def test_zero_raw_json_fence_handling(self):
        html = _html()
        assert "['json','jsonc','ndjson','jsonl'].includes(seg.lang)" in html
        assert 'fmtEvent(seg.code)' in html
        assert "trim.startsWith('[')&&trim.endsWith(']')" in html
        assert "```action\\s*[\\s\\S]*?```" in html  # action fences stripped
        md = html[html.find('function md('):html.find('window.handleActionBtn=')]
        assert 'fmtEvent(seg.code)' in md
        assert 'JSON.parse(trim)' in md
        fmt = _func(html, 'fmtObj')
        assert 'JSON.stringify' not in fmt  # nested objects summarized, not dumped

    def test_mermaid_async_safe(self):
        html = _html()
        assert 'const {svg}=mermaid.render' not in html
        fn = _func(html, 'renderMermaidBlock')
        assert "typeof res.then==='function'" in fn
        assert 'res.then(out=>' in fn
        assert 'mermaid-loading' in fn
        assert '_mermaidFallbackHtml' in fn
        assert '.mermaid-loading{' in html

    def test_rich_rendering_css_and_tables(self):
        html = _html()
        for css in ('.bubble pre{', '.bubble pre code{', '.bubble table{',
                    '.bubble th{', '.bubble details{', '.mermaid-block{',
                    '.bubble details .det-body{'):
            assert css in html
        assert "html+=`<pre><code class=\"lang-${escAttr(seg.lang||'text')}\">" in html
        assert 'flushTable' in html and '<table><thead>' in html

    def test_wave_modal_show_class_fixed(self):
        html = _html()
        show = html[html.find('window.showWaveForm='):html.find('window.submitWave=')]
        assert 'modal.classList.add(\'show\')' in show
        assert 'window.closeWaveForm=' in html
        assert 'onclick="closeWaveForm()"' in html


class TestV4Palette:
    def test_palette_dom_and_aria(self):
        html = _html()
        assert 'id="cmdk"' in html
        assert 'role="dialog"' in html and 'aria-modal="true"' in html
        assert 'id="cmdk-input"' in html and 'id="cmdk-list"' in html
        assert 'oninput="renderPalette()"' in html
        assert 'onkeydown="paletteKeydown(event)"' in html
        assert '.cmdk-box{' in html and '.cmdk-item{' in html

    def test_cmd_k_shortcut_wired(self):
        html = _html()
        assert "document.addEventListener('keydown',e=>{" in html
        assert "(e.metaKey||e.ctrlKey)&&String(e.key||'').toLowerCase()==='k'" in html
        assert 'e.preventDefault()' in html
        assert 'openPalette()' in html and 'closePalette()' in html

    def test_palette_commands_required_jumps(self):
        html = _html()
        block = html[html.find('const PALETTE_ACTIONS=['):html.find('let _PALETTE_ITEMS=[]')]
        assert "window.location.href='/topology'" in block
        assert "switchTab('agents')" in block
        assert "switchTab('train')" in block
        assert "switchTab('memory')" in block
        assert 'openDirectionModal()' in block
        assert 'Set direction / record decision' in block
        assert '_saveDirection' in html
        assert "label:`Set direction: \"${raw}\"`" in html or 'Set direction:' in html

    def test_palette_keyboard_navigation(self):
        html = _html()
        fn = _func(html, 'paletteKeydown')
        for key in ('ArrowDown', 'ArrowUp', 'Enter', 'Escape'):
            assert key in fn
        assert 'paletteMove(1)' in fn and 'paletteMove(-1)' in fn
        assert 'runPaletteItem(_PALETTE_IDX)' in fn

    def test_switch_tab_supports_all_panels(self):
        html = _html()
        sw = _func(html, 'switchTab')
        assert 'aria-selected' in sw
        for t in ('tracks', 'agents', 'handoffs', 'assign', 'cost', 'train', 'memory', 'topology'):
            assert f"'{t}'" in html
        assert "if(name==='topology')loadTopologyTab();" in sw


class TestV4PolishA11y:
    def test_reduced_motion_and_focus_visible(self):
        html = _html()
        assert '@media (prefers-reduced-motion:reduce){' in html
        assert ':focus-visible{outline:2px solid var(--accent)' in html
        assert 'transition-duration:.001ms!important' in html

    def test_motion_transitions_and_tabular_nums(self):
        html = _html()
        assert '--ease:cubic-bezier(.4,0,.2,1)' in html
        assert 'transition:border-color .18s var(--ease),box-shadow .18s var(--ease)' in html
        assert 'font-variant-numeric:tabular-nums' in html
        assert 'animation:tab-in .18s var(--ease)' in html
        assert 'html{scrollbar-gutter:stable}' in html

    def test_tabs_accessible(self):
        html = _html()
        assert 'role="tablist"' in html
        assert 'role="tab"' in html and 'aria-selected=' in html
        assert 'aria-label="Control center panels"' in html

    def test_theme_toggle_and_persistence(self):
        html = _html()
        assert 'function toggleTheme(){' in html
        assert "localStorage.setItem('voyage_theme',t)" in html
        assert '$(\'#theme\').onclick=toggleTheme;' in html

    def test_toast_and_modal_polish(self):
        html = _html()
        assert 'backdrop-filter:blur(3px)' in html
        assert '@keyframes pop-in{' in html
        assert '.toast{transition:opacity .2s var(--ease),transform .2s var(--ease)' in html


class TestV4AuditFixes:
    """FABLE Stage 3 audit gaps — guards against live-data/UX regressions."""

    def test_esc_is_string_safe_for_numeric_fields(self):
        html = _html()
        assert "const esc = s => String(s==null?'':s).replace(" in html
        assert 'esc(b.batch_no)' in html
        assert 'esc(rc)' in html

    def test_train_verification_numeric_passed_supported(self):
        render = _func(_html(), 'renderTrainTab')
        assert 'Number(v.passed)===1' in render
        assert "String(v.status||'').toLowerCase()==='passed'" in render

    def test_stage_step_state_overrides_neutral_background(self):
        html = _html()
        for cls in ('done', 'active', 'blocked'):
            assert f'.stage-step.{cls}{{background:transparent;border:0}}' in html

    def test_crew_strip_loaded_in_refresh_and_interval_still(self):
        html = _html()
        ref = _func(html, 'refreshPanel')
        assert 'loadCrewStrip()' in ref
        assert 'setInterval(loadCrewStrip, 5000);' in html
        crew = _extract_crew(html)
        assert 'if(sig===_CREW_SIG&&lanes.querySelector' in crew
        assert 'renderBottleneckStrip();return;' in crew

    def test_palette_shows_all_commands(self):
        html = _html()
        assert 'return matched.slice(0,20);' in html
        block = html[html.find('const PALETTE_ACTIONS=['):html.find('let _PALETTE_ITEMS=[]')]
        ids = re.findall(r"\{id:'([^']+)'", block)
        assert len(ids) == 14
        assert len(ids) <= 20

    def test_memory_tab_visible_poll(self):
        html = _html()
        assert "const t=$('#tab-memory');if(t&&!t.hidden)loadMemoryTab();" in html
        assert 'setInterval(()=>{const t=$(\'#tab-memory\')' in html

    def test_stream_pin_is_respected(self):
        html = _html()
        fn = _func(html, 'scrollStreamBottom')
        assert 'if(force)_STREAM_PIN=true;' in fn
        assert 'if(!_STREAM_PIN)return;' in fn
        render = _func(html, 'renderStream')
        assert '_STREAM_PIN=true;' in render

    def test_hops_reads_retry_count_live_field(self):
        fn = _func(_html(), '_runHops')
        assert "'retry_count'" in fn

    def test_minor_a11y_and_cleanup(self):
        html = _html()
        assert 'id="track-modal" role="dialog" aria-modal="true"' in html
        assert 'id="wave-chain" class="modal" role="dialog" aria-modal="true"' in html
        assert 'aria-label="Decision topic"' in html
        assert 'aria-label="Search context memory"' in html
        assert 'aria-label="Nudge message"' in html
        assert "if($('#dir-topic'))$('#dir-topic').value='';" in html
        stuck = _func(html, 'renderStuckCards')
        assert "stuck.innerHTML='';" in stuck
        crew = _extract_crew(html)
        assert "${logsOpen?'⏸ Live Logs':'📜 Live Logs'}" in crew
        render = _func(html, 'renderTrainTab')
        assert 'crew-load-bar' in render and '.crew-load-bar{' in html
        assert 'loadPct' in render


class TestV4SafetyAndSyntax:
    def test_js_syntax_valid(self):
        js = _extract_script(_html())
        with tempfile.NamedTemporaryFile(mode='w', suffix='.js', delete=False) as f:
            f.write(js)
            path = f.name
        try:
            r = subprocess.run([_node_bin(), '--check', path],
                               capture_output=True, timeout=15)
            assert r.returncode == 0, r.stderr.decode()[:2000]
        finally:
            os.unlink(path)

    def test_no_banned_product_tokens(self):
        html = _html()
        forbidden = [r'\bA' r'TOM\b', r'\bSIT\b', r'\bQWM\b', r'\bHelix\b',
                     r'\bAIHub\b', r'\bOpenCode\b', r'\bWARP\b', r'\bam' r'agi\b',
                     r'\bblip[_-]?media\b', r'service-' r'isolation']
        hits = []
        for pat in forbidden:
            rx = re.compile(pat, re.IGNORECASE)
            for m in rx.finditer(html):
                hits.append(m.group(0))
        assert not hits, f'banned tokens leaked into UI: {hits}'

    def test_no_config_track_names_hardcoded(self):
        import yaml
        cfg = yaml.safe_load(Path('config/program.yaml').read_text())
        names = [t['name'] for t in cfg['tracks']]
        html = _html()
        for n in names:
            assert n not in html, f'track name {n!r} hardcoded in UI'

    def test_new_renderers_escape_output(self):
        html = _html()
        for fn_name in ('renderTrainTab', 'renderMemoryTab', 'searchMemory'):
            fn = _func(html, fn_name)
            assert 'esc(' in fn, f'{fn_name} must escape text'
        train = _func(html, 'renderTrainTab')
        assert 'escAttr(' in train
        mem = _func(html, 'renderMemoryTab')
        assert 'escAttr(' in mem
        pal = html[html.find('function renderPalette(){'):html.find('function runPaletteItem(')]
        assert 'esc(c.label)' in pal and 'esc(c.hint' in pal

    def test_pure_js_helpers_behaviour(self):
        html = _html()
        src = '\n'.join([
            _func(html, '_startEpoch'),
            _func(html, '_runHops'),
            _func(html, 'computeStage'),
            _func(html, 'normalizeTrainBatches'),
            _func(html, 'normalizeMemoryItems'),
        ])
        probe = r"""
const assert=require('assert');
assert.strictEqual(_startEpoch('2026-12-27T06:47:59Z'), Date.parse('2026-12-27T06:47:59Z')/1000);
assert.strictEqual(_startEpoch(1700000000), 1700000000);
assert.strictEqual(_startEpoch(1700000000000), 1700000000);
const h0=_runHops({hop_count:2});
assert.strictEqual(h0,2);
assert.strictEqual(_runHops({kick_count:1}),1);
assert.strictEqual(_runHops({retry_count:2}),2);
assert.strictEqual(_runHops({}),0);
const st=computeStage({phase:'verify'});
assert.deepStrictEqual(st.stages,['Plan','Code','Verify','PR/CI','Handoff','Done']);
assert.strictEqual(st.currentIdx,2);
assert.deepStrictEqual(st.states,['done','done','active','blocked','blocked','blocked']);
assert.strictEqual(computeStage({phase:'implement'}).currentPhase,'Code');
assert.strictEqual(computeStage({phase:'pr'}).currentPhase,'PR/CI');
assert.strictEqual(computeStage({phase:'done'}).currentIdx,5);
assert.strictEqual(normalizeTrainBatches({batches:[{status:'queued'}]}).length,1);
assert.strictEqual(normalizeTrainBatches({train:{status:'deploying'},queue:[{status:'queued'}]}).length,2);
assert.strictEqual(normalizeTrainBatches({ok:true}).length,0);
assert.strictEqual(normalizeTrainBatches([{status:'done'}]).length,1);
assert.strictEqual(normalizeMemoryItems({items:[1,2]}).length,2);
assert.strictEqual(normalizeMemoryItems({memory:[1]}).length,1);
assert.strictEqual(normalizeMemoryItems({ok:true,chunks:[{chunk_id:'c1'}]}).length,1);
assert.strictEqual(normalizeMemoryItems({ok:true}).length,0);
const real=normalizeTrainBatches({ok:true,current:{id:'t1',status:'deploying'},trains:[{id:'t1',status:'deploying'}],queue:[{train_id:'t1',pr_ref:'pr-1',status:'queued'}],slots:[]});
assert.strictEqual(real.length,1);
assert.strictEqual(real[0].items.length,1);
assert.strictEqual(real[0].items[0].pr_ref,'pr-1');
const qonly=normalizeTrainBatches({ok:true,trains:[],queue:[{pr_ref:'pr-2',namespace:'dev-a'}]});
assert.strictEqual(qonly.length,1);
assert.strictEqual(qonly[0].items.length,1);
assert.strictEqual(qonly[0].status,'queued');
console.log('ok');
"""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.js', delete=False) as f:
            f.write(src + '\n' + probe)
            path = f.name
        try:
            r = subprocess.run([_node_bin(), path], capture_output=True, timeout=15)
            assert r.returncode == 0, r.stderr.decode()[:2000]
            assert b'ok' in r.stdout
        finally:
            os.unlink(path)


class TestV4UXPolish:
    """Tests for VOYAGE v4 UX polish: table fix, lane rail, follow-up buttons."""

    def test_table_separator_rows_never_rendered(self):
        """flushTable must filter out separator rows before rendering headers."""
        html = _html()
        assert 'isSep' in html
        assert 'nonSep' in html or 'filter(r=>' in html
        flush = html[html.find('const flushTable='):html.find('const flushTable=')+1200]
        assert 'isSep' in flush
        assert '[hdr,...body]=nonSep' in flush or ('nonSep' in flush and '[hdr' in flush)

    def test_no_separator_as_header_hdr_sep_body_pattern_gone(self):
        """Old broken pattern [hdr,sep,...body]=tableRows must not exist."""
        html = _html()
        assert '[hdr,sep,...body]=tableRows' not in html

    def test_table_full_width_css(self):
        html = _html()
        assert '.bubble .chat-table{width:100%' in html
        assert 'overflow-wrap:anywhere' in html
        assert 'chat-table' in html

    def test_status_pill_badges_in_table(self):
        html = _html()
        assert 'statusPill' in html
        assert 'st-pill' in html
        assert '.st-pill{' in html
        assert '.st-pill.st-done{' in html
        assert '.st-pill.st-blocked{' in html

    def test_collapsible_tables_gt5_rows(self):
        html = _html()
        assert 'tbl-more-btn' in html
        assert 'toggleTableRows' in html
        assert 'Show all' in html
        assert '_tblSeq' in html

    def test_follow_up_buttons_in_chat(self):
        html = _html()
        assert 'buildFollowUpBtns' in html
        assert 'follow-up-btns' in html
        assert '.follow-up-btns{' in html
        fn = html[html.find('function buildFollowUpBtns'):html.find('function buildFollowUpBtns')+800]
        assert 'switchTab' in fn
        assert 'sweepMonitor' in fn

    def test_lane_mini_pill_compact_rail(self):
        html = _html()
        assert 'lane-mini' in html
        assert '.lane-mini{' in html
        assert 'openLaneDetail' in html
        assert 'lm-dot' in html
        assert 'lm-elapsed' in html

    def test_lane_detail_panel_dom_and_css(self):
        html = _html()
        assert 'id="lane-detail-panel"' in html
        assert '.lane-detail-panel{' in html
        assert 'closeLaneDetail' in html
        assert 'ldp-head' in html
        assert '.ldp-head{' in html

    def test_node_check_still_passes(self):
        import os, shutil, subprocess, tempfile
        js = _extract_script(_html())
        with tempfile.NamedTemporaryFile(mode='w', suffix='.js', delete=False) as f:
            f.write(js)
            path = f.name
        try:
            node = shutil.which('node') or 'node'
            r = subprocess.run([node, '--check', path], capture_output=True, timeout=15)
            assert r.returncode == 0, r.stderr.decode()[:2000]
        finally:
            os.unlink(path)


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
