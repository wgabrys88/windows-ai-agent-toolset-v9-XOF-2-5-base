"""
Three-body hierarchy agent system with dual-mode operation.
Supports visual automation and text-only analysis.
"""

import base64
import json
import os
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from windows_primitives import (
    CONFIG, TIMING, FEATURES, VK_MAP, Coordinate, TextDocument,
    init_dpi, get_screen_size, capture_png, move_mouse, click, double_click,
    right_click, drag, scroll_action, type_text, press_key, load_text_document
)

from memory_and_tools import (
    ToolCall, ClickArgs, DragArgs, TypeTextArgs, PressKeyArgs, ScrollArgs,
    ReportCompletionArgs, SpawnExecutorArgs, UpdatePhaseToolsArgs, TextAnalysisArgs,
    TACTICIAN_TOOLS, VISUAL_TOOLS, TEXT_TOOLS, VISUAL_TOOL_REGISTRY, TEXT_TOOL_REGISTRY,
    AgentMemory, MemoryConfig, ActionRecord, ContextBuilder,
    normalize_phase, apply_tool_floor, ensure_tools_for_phase
)

TACTICIAN_INTERVAL = 5

STRATEGIST_VISUAL = """You are a General for Windows desktop automation.

INPUT: User mission + initial screenshot.

OUTPUT (6 sections):
1. MISSION RESTATEMENT
2. PHASE 1: RECONNAISSANCE
3. INTERMEDIATE PHASE OPTIONS (4-7)
4. FINAL PHASE: VERIFICATION
5. OPERATIONAL RISKS
6. FIELD COMMANDER DIRECTIVES

Output exactly 6 sections."""

STRATEGIST_TEXT = """You are a General for text document analysis.

INPUT: User analysis mission + document content.

OUTPUT (6 sections):
1. MISSION RESTATEMENT
2. PHASE 1: RECONNAISSANCE
3. INTERMEDIATE PHASE OPTIONS (4-7)
4. FINAL PHASE: VERIFICATION
5. OPERATIONAL RISKS
6. FIELD COMMANDER DIRECTIVES

Output exactly 6 sections."""

TACTICIAN_TEMPLATE = """You are a Field Commander managing mission:

{mission}

STRATEGIC DOCTRINE:
{doctrine}

ROLE:
- Assess phase via current state
- Transition phases based on evidence
- Spawn phase-specific Executor configs

TOOLS:
1. spawn_executor_prompt - Create Executor system prompt
2. update_phase_tools - Define tool subset

CRITICAL:
- Only spawn when phase actually changes
- Always output both tools together"""

EXECUTOR_BASE = """You are an Operative executing actions.

RULES:
- ONE tool call per turn
- Do NOT repeat same tool+position more than 2 times
- If loop warning appears, change approach immediately
- Justification: 50+ words

COORDINATES (visual mode):
- [x,y] in 0-1000 scale
- (0,0) top-left, (1000,1000) bottom-right"""

EXECUTOR_FALLBACK = """Execute ONE action per turn based on phase goals.

Justification: 50+ words per action.

CRITICAL:
- Single action only
- Only interact with visible elements
- Do not repeat same action more than 2 times"""

@dataclass
class AgentState:
    task: str
    screenshot: Optional[bytes] = None
    document: Optional[TextDocument] = None
    screen_dims: Tuple[int, int] = (1920, 1080)
    turn: int = 0
    
    memory: AgentMemory = field(default_factory=lambda: AgentMemory(MemoryConfig(
        max_recent_items=10, max_context_items=8, loop_detection_window=5,
        loop_detection_threshold=FEATURES.LOOP_DETECTION_THRESHOLD,
        enable_full_archive=FEATURES.ENABLE_FULL_ARCHIVE,
        enable_loop_detection=FEATURES.ENABLE_ACTIVE_LOOP_PREVENTION
    )))
    context_builder: Optional[ContextBuilder] = None
    
    strategist_doctrine: str = ""
    tactician_prompt: str = ""
    current_executor_prompt: Optional[str] = None
    current_phase: str = "INIT"
    current_tool_names: List[str] = field(default_factory=list)
    
    def __post_init__(self):
        self.context_builder = ContextBuilder(self.memory)
    
    def increment_turn(self):
        self.turn += 1
    
    def update_screenshot(self, png: bytes):
        if not CONFIG.TEXT_ONLY_MODE:
            self.screenshot = png
    
    def apply_executor_updates(self, prompt: Optional[str] = None, phase: Optional[str] = None, tool_names: Optional[List[str]] = None):
        if prompt is not None:
            self.current_executor_prompt = prompt
        if phase is not None:
            self.current_phase = normalize_phase(phase)
        if tool_names is not None:
            self.current_tool_names = apply_tool_floor(self.current_phase, tool_names, CONFIG.TEXT_ONLY_MODE)
    
    def get_executor_tools(self) -> List[Dict]:
        if not self.current_tool_names:
            return []
        registry = TEXT_TOOL_REGISTRY if CONFIG.TEXT_ONLY_MODE else VISUAL_TOOL_REGISTRY
        return [registry[name] for name in self.current_tool_names if name in registry]
    
    def get_history_context(self) -> str:
        return self.context_builder.build_history_context(self.task, self.strategist_doctrine, self.current_phase, self.turn)

def save_screenshot(png: bytes, turn: int) -> str:
    os.makedirs(CONFIG.DUMP_DIR, exist_ok=True)
    path = os.path.join(CONFIG.DUMP_DIR, f"{CONFIG.DUMP_PREFIX}{turn:04d}.png")
    with open(path, "wb") as f:
        f.write(png)
    return path

def post_json(payload: Dict[str, Any]) -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    req = urllib.request.Request(CONFIG.LMSTUDIO_ENDPOINT, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=CONFIG.LMSTUDIO_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        raise RuntimeError(f"API call failed: {e}")

def loop_recovery_action(state: AgentState) -> None:
    if not FEATURES.ENABLE_LOOP_RECOVERY or CONFIG.TEXT_ONLY_MODE:
        return
    if not state.memory.should_recover(state.turn, FEATURES.LOOP_RECOVERY_COOLDOWN_TURNS):
        return
    sw, sh = get_screen_size()
    try:
        press_key("esc")
        time.sleep(0.15)
        cx, cy = sw // 2, sh // 2
        move_mouse(cx, cy)
        time.sleep(0.05)
        move_mouse(min(cx + 12, sw - 1), cy)
        time.sleep(0.05)
        move_mouse(cx, cy)
        time.sleep(0.10)
        if FEATURES.LOOP_RECOVERY_CLICK_START:
            move_mouse(20, max(sh - 20, 0))
            time.sleep(0.05)
            click()
            time.sleep(0.15)
        press_key("ctrl+esc")
        time.sleep(TIMING.UI_RENDER)
        state.memory.mark_recovery(state.turn, "terminal_loop_detected")
        print("Loop recovery executed")
    except Exception as e:
        print(f"Loop recovery failed: {e}")

def execute_visual_tool(tool_call: ToolCall, sw: int, sh: int) -> str:
    args = tool_call.arguments
    
    if tool_call.name in ("click_element", "double_click_element", "right_click_element"):
        if not isinstance(args, ClickArgs) or not args.label:
            return "Error: label required"
        px, py = args.position.to_pixels(sw, sh)
        move_mouse(px, py)
        time.sleep(TIMING.CURSOR_SETTLE)
        if tool_call.name == "click_element":
            click()
            action_name = "Clicked"
        elif tool_call.name == "double_click_element":
            double_click()
            action_name = "Double-clicked"
        else:
            right_click()
            action_name = "Right-clicked"
        time.sleep(TIMING.UI_RENDER)
        return f"{action_name}: {args.label}"
    
    elif tool_call.name == "drag_element":
        if not isinstance(args, DragArgs) or not args.label:
            return "Error: label required"
        sx, sy = args.start.to_pixels(sw, sh)
        ex, ey = args.end.to_pixels(sw, sh)
        drag(sx, sy, ex, ey)
        time.sleep(TIMING.UI_RENDER)
        return f"Dragged {args.label}"
    
    elif tool_call.name == "type_text":
        if not isinstance(args, TypeTextArgs) or not args.text:
            return "Error: text required"
        type_text(args.text)
        time.sleep(TIMING.UI_RENDER)
        return f"Typed: {args.text[:50]}"
    
    elif tool_call.name == "press_key":
        if not isinstance(args, PressKeyArgs) or not args.key:
            return "Error: key required"
        key = args.key.strip().lower()
        parts = [p.strip() for p in key.split("+")]
        for part in parts:
            if part not in VK_MAP:
                return f"Error: Unknown key '{part}'"
        press_key(key)
        time.sleep(TIMING.UI_RENDER)
        return f"Pressed: {key}"
    
    elif tool_call.name in ("scroll_down", "scroll_up"):
        move_mouse(sw // 2, sh // 2)
        time.sleep(TIMING.CURSOR_SETTLE)
        scroll_action(-1 if tool_call.name == "scroll_down" else 1)
        time.sleep(TIMING.UI_RENDER)
        return "Scrolled down" if tool_call.name == "scroll_down" else "Scrolled up"
    
    return f"Error: unknown tool '{tool_call.name}'"

def execute_text_tool(tool_call: ToolCall) -> str:
    if tool_call.name == "analyze_text":
        args = tool_call.arguments
        if not isinstance(args, TextAnalysisArgs) or not args.focus_area:
            return "Error: focus_area required"
        return f"Analyzed section '{args.focus_area}'"
    return f"Error: unknown text tool '{tool_call.name}'"

def invoke_strategist(task: str, screenshot: Optional[bytes] = None, document: Optional[TextDocument] = None) -> str:
    if CONFIG.TEXT_ONLY_MODE:
        if not document:
            return "Error: No document provided"
        try:
            resp = post_json({
                "model": CONFIG.LMSTUDIO_MODEL,
                "messages": [
                    {"role": "system", "content": STRATEGIST_TEXT},
                    {"role": "user", "content": f"Mission: {task}\n\n{document.to_context_string()}"}
                ],
                "temperature": 0.3,
                "max_tokens": 1200
            })
            return resp["choices"][0]["message"].get("content", "").strip()
        except Exception as e:
            return f"Strategist failed: {e}"
    else:
        if not screenshot:
            return "Error: No screenshot provided"
        b64 = base64.b64encode(screenshot).decode("ascii")
        try:
            resp = post_json({
                "model": CONFIG.LMSTUDIO_MODEL,
                "messages": [
                    {"role": "system", "content": STRATEGIST_VISUAL},
                    {"role": "user", "content": [
                        {"type": "text", "text": f"Mission: {task}"},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
                    ]}
                ],
                "temperature": 0.3,
                "max_tokens": 1200
            })
            return resp["choices"][0]["message"].get("content", "").strip()
        except Exception as e:
            return f"Strategist failed: {e}"

def invoke_tactician(state: AgentState) -> Tuple[Optional[str], Optional[str], Optional[List[str]]]:
    history_text = state.get_history_context()
    
    if CONFIG.TEXT_ONLY_MODE:
        doc_context = state.document.to_context_string() if state.document else ""
        prompt = f"{history_text}\n\nCURRENT DOCUMENT STATE:\n{doc_context}\n\nASSESSMENT:\n1. Phase status\n2. If transition: spawn_executor_prompt + update_phase_tools\n3. If continuing: brief status"
        
        try:
            resp = post_json({
                "model": CONFIG.LMSTUDIO_MODEL,
                "messages": [
                    {"role": "system", "content": state.tactician_prompt},
                    {"role": "user", "content": prompt}
                ],
                "tools": TACTICIAN_TOOLS,
                "tool_choice": "auto",
                "temperature": 0.4,
                "max_tokens": 800
            })
        except Exception as e:
            print(f"Tactician failed: {e}")
            return (None, None, None)
    else:
        b64 = base64.b64encode(state.screenshot).decode("ascii")
        prompt = f"{history_text}\n\nCURRENT SCREENSHOT: [below]\n\nASSESSMENT:\n1. Phase status\n2. If transition: spawn_executor_prompt + update_phase_tools\n3. If continuing: brief status"
        
        try:
            resp = post_json({
                "model": CONFIG.LMSTUDIO_MODEL,
                "messages": [
                    {"role": "system", "content": state.tactician_prompt},
                    {"role": "user", "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
                    ]}
                ],
                "tools": TACTICIAN_TOOLS,
                "tool_choice": "auto",
                "temperature": 0.4,
                "max_tokens": 800
            })
        except Exception as e:
            print(f"Tactician failed: {e}")
            return (None, None, None)
    
    msg = resp["choices"][0]["message"]
    tool_calls = msg.get("tool_calls")
    
    if not tool_calls:
        print(f"Tactician: {msg.get('content', 'No updates')[:150]}")
        return (None, None, None)
    
    executor_prompt = None
    phase_name = None
    tool_names = None
    saw_spawn = False
    saw_tools = False
    
    for tc_dict in tool_calls:
        try:
            tc = ToolCall.from_api_response(tc_dict)
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            print(f"Tool parse error: {e}")
            continue
        
        if tc.name == "spawn_executor_prompt":
            spawn_args = tc.arguments
            executor_prompt = spawn_args.prompt
            phase_name = spawn_args.phase
            saw_spawn = True
            print(f"Executor spawned for phase: {phase_name}")
        elif tc.name == "update_phase_tools":
            tools_args = tc.arguments
            tool_names = tools_args.tool_names
            saw_tools = True
            print(f"Tools updated: {tool_names}")
    
    if saw_spawn and not saw_tools:
        healed_phase = normalize_phase(phase_name or state.current_phase)
        tool_names = ensure_tools_for_phase(healed_phase, None, CONFIG.TEXT_ONLY_MODE)
        print(f"Auto-heal: filling tools for {healed_phase}: {tool_names}")
    
    return (executor_prompt, phase_name, tool_names)

def invoke_executor(state: AgentState) -> Optional[ToolCall]:
    if not state.current_executor_prompt:
        print("No executor prompt - waiting for tactician")
        return None
    
    executor_tools = state.get_executor_tools()
    if not executor_tools:
        print("No tools - using fallback")
        executor_tools = TEXT_TOOLS if CONFIG.TEXT_ONLY_MODE else VISUAL_TOOLS
    
    history_text = state.get_history_context()
    
    if CONFIG.TEXT_ONLY_MODE:
        doc_context = state.document.to_context_string() if state.document else ""
        prompt = f"{history_text}\n\nCURRENT DOCUMENT:\n{doc_context}\n\nEXECUTE: ONE action. Justification: 50+ words."
        
        is_looping = state.memory.detect_loop()
        temperature = CONFIG.LMSTUDIO_TEMPERATURE * 1.5 if is_looping else CONFIG.LMSTUDIO_TEMPERATURE
        
        try:
            resp = post_json({
                "model": CONFIG.LMSTUDIO_MODEL,
                "messages": [
                    {"role": "system", "content": EXECUTOR_BASE + "\n\n" + state.current_executor_prompt},
                    {"role": "user", "content": prompt}
                ],
                "tools": executor_tools,
                "tool_choice": "auto",
                "temperature": temperature,
                "max_tokens": CONFIG.LMSTUDIO_MAX_TOKENS
            })
        except Exception as e:
            print(f"Executor failed: {e}")
            return None
    else:
        b64 = base64.b64encode(state.screenshot).decode("ascii")
        prompt = f"{history_text}\n\nCURRENT SCREENSHOT: [below]\n\nEXECUTE: ONE action. Justification: 50+ words."
        
        is_looping = state.memory.detect_loop()
        temperature = CONFIG.LMSTUDIO_TEMPERATURE * 1.5 if is_looping else CONFIG.LMSTUDIO_TEMPERATURE
        
        try:
            resp = post_json({
                "model": CONFIG.LMSTUDIO_MODEL,
                "messages": [
                    {"role": "system", "content": EXECUTOR_BASE + "\n\n" + state.current_executor_prompt},
                    {"role": "user", "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
                    ]}
                ],
                "tools": executor_tools,
                "tool_choice": "auto",
                "temperature": temperature,
                "max_tokens": CONFIG.LMSTUDIO_MAX_TOKENS
            })
        except Exception as e:
            print(f"Executor failed: {e}")
            return None
    
    msg = resp["choices"][0]["message"]
    tool_calls = msg.get("tool_calls")
    
    if not tool_calls:
        print(f"No tool calls: {msg.get('content', '')[:100]}")
        return None
    
    try:
        return ToolCall.from_api_response(tool_calls[0])
    except (ValueError, KeyError, json.JSONDecodeError) as e:
        print(f"Tool parse error: {e}")
        return None

def run_agent(state: AgentState) -> str:
    for iteration in range(CONFIG.MAX_STEPS):
        state.increment_turn()
        
        loop_detected = state.memory.detect_loop()
        if loop_detected:
            loop_recovery_action(state)
        
        screenshot_path = ""
        sw, sh = state.screen_dims
        
        if not CONFIG.TEXT_ONLY_MODE:
            cap_w, cap_h = (CONFIG.LOOP_IMAGE_W, CONFIG.LOOP_IMAGE_H) if loop_detected else (CONFIG.AGENT_IMAGE_W, CONFIG.AGENT_IMAGE_H)
            png, sw, sh = capture_png(cap_w, cap_h)
            screenshot_path = save_screenshot(png, state.turn)
            state.update_screenshot(png)
        
        print(f"\n{'='*70}\nTURN {state.turn} | Phase: {state.current_phase}\n{'='*70}")
        
        if loop_detected and state.memory.last_recovery_turn == state.turn:
            state.memory.add_action(ActionRecord(
                turn=state.turn,
                tool="system_loop_recovery",
                args={"reason": state.memory.last_recovery_reason},
                justification="Automated recovery",
                result="Recovery executed",
                screenshot=screenshot_path
            ))
        
        if state.turn == 1 or state.turn % TACTICIAN_INTERVAL == 0 or loop_detected:
            print("[TACTICIAN] Oversight...")
            
            executor_prompt, phase_name, tool_names = invoke_tactician(state)
            
            if executor_prompt is not None:
                state.apply_executor_updates(prompt=executor_prompt)
            if phase_name is not None:
                state.apply_executor_updates(phase=phase_name)
            if tool_names is not None:
                state.apply_executor_updates(tool_names=tool_names)
            
            if state.current_executor_prompt and not state.current_tool_names:
                state.apply_executor_updates(tool_names=ensure_tools_for_phase(state.current_phase, None, CONFIG.TEXT_ONLY_MODE))
            
            if state.turn == 1 and not state.current_executor_prompt:
                print("Tactician no prompt - using fallback")
                state.apply_executor_updates(
                    prompt=EXECUTOR_FALLBACK,
                    phase="RECONNAISSANCE",
                    tool_names=ensure_tools_for_phase("RECONNAISSANCE", None, CONFIG.TEXT_ONLY_MODE)
                )
            
            time.sleep(TIMING.TURN_DELAY)
        
        if state.current_executor_prompt:
            print("[EXECUTOR] Action...")
            
            tool_call = invoke_executor(state)
            
            if not tool_call:
                print("No action taken")
                time.sleep(TIMING.TURN_DELAY)
                continue
            
            if tool_call.name == "report_completion":
                completion_args = tool_call.arguments
                if len(completion_args.evidence.strip()) < 100:
                    print("Insufficient evidence")
                    time.sleep(TIMING.TURN_DELAY)
                    continue
                
                print(f"\n{'='*70}\nMISSION COMPLETE\n{'='*70}\nEvidence: {completion_args.evidence}\n{'='*70}\n")
                return f"Completed in {state.turn} turns"
            
            print(f"Action: {tool_call.name}")
            
            if CONFIG.TEXT_ONLY_MODE:
                result = execute_text_tool(tool_call)
            else:
                result = execute_visual_tool(tool_call, sw, sh)
            
            success = not result.startswith("Error:")
            print(f"{'SUCCESS' if success else 'ERROR'}: {result}")
            
            justification = ""
            if hasattr(tool_call.arguments, 'justification'):
                justification = tool_call.arguments.justification
            
            state.memory.add_action(ActionRecord(
                turn=state.turn,
                tool=tool_call.name,
                args=tool_call.arguments,
                justification=justification,
                result=result,
                screenshot=screenshot_path
            ))
        else:
            print("Waiting for tactician...")
        
        time.sleep(TIMING.TURN_DELAY)
    
    return f"Max iterations reached ({CONFIG.MAX_STEPS} turns)"

def main() -> None:
    if not CONFIG.TEXT_ONLY_MODE:
        init_dpi()
    
    mode = "TEXT-ONLY" if CONFIG.TEXT_ONLY_MODE else "VISUAL"
    print(f"\n{'='*70}\nTHREE-BODY HIERARCHY AGENT - {mode} MODE\n{'='*70}")
    print(f"Max Steps: {CONFIG.MAX_STEPS}")
    print(f"Tactician Interval: {TACTICIAN_INTERVAL}\n{'='*70}\n")
    
    task = input("Mission: ").strip()
    if not task:
        sys.exit("Error: Mission required")
    
    if CONFIG.TEXT_ONLY_MODE:
        doc_path = input(f"Document path [{CONFIG.TEXT_INPUT_PATH}]: ").strip() or CONFIG.TEXT_INPUT_PATH
        try:
            document = load_text_document(doc_path)
            print(f"Loaded: {document.path}\n")
        except FileNotFoundError as e:
            sys.exit(f"Error: {e}")
        
        print(f"{'='*70}\nPHASE 0: STRATEGIC COMMAND\n{'='*70}\n")
        doctrine = invoke_strategist(task, document=document)
        print(f"Doctrine:\n{doctrine}\n")
        
        state = AgentState(task=task, document=document)
    else:
        time.sleep(TIMING.STARTUP_DELAY)
        png, sw, sh = capture_png(CONFIG.AGENT_IMAGE_W, CONFIG.AGENT_IMAGE_H)
        path = save_screenshot(png, 0)
        print(f"Initial recon: {path}\n")
        
        print(f"{'='*70}\nPHASE 0: STRATEGIC COMMAND\n{'='*70}\n")
        doctrine = invoke_strategist(task, screenshot=png)
        print(f"Doctrine:\n{doctrine}\n")
        
        state = AgentState(task=task, screenshot=png, screen_dims=(sw, sh))
    
    state.strategist_doctrine = doctrine
    state.tactician_prompt = TACTICIAN_TEMPLATE.format(mission=task, doctrine=doctrine)
    
    print(f"{'='*70}\nPHASE 1: FIELD OPERATIONS\n{'='*70}\n")
    
    try:
        result = run_agent(state)
        print(f"\n{'='*70}\nMISSION DEBRIEF\n{'='*70}\nStatus: {result}\nTurns: {state.turn}\nPhase: {state.current_phase}")
        if state.memory.archive:
            print(f"Archive: {len(state.memory.archive)} actions")
        print(f"{'='*70}\n")
    except KeyboardInterrupt:
        print(f"\n\nMission Aborted - {state.turn} turns in {state.current_phase}")
        sys.exit(1)
    except Exception as e:
        print(f"\nFatal Error: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        raise

if __name__ == "__main__":
    main()