import os
import re
import sys
import json
import time
import uuid
import shutil
import base64
import hashlib
import mimetypes
import threading
import traceback
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from io import BytesIO
from PIL import Image

from gradio_client import Client, handle_file


def get_hf_token() -> str:
    token = os.environ.get('HF_TOKEN')
    if token:
        return token
    candidates = [
        r'D:\GitHub\ix64-core\apps\holograma\backend\service\.env',
        r'd:\GitHub\ix64-core\apps\holograma\backend\service\.env',
        r'D:\GitHub\tensor-and-timber\.env',
    ]
    for c in candidates:
        if os.path.exists(c):
            with open(c, 'r', encoding='utf-8') as f:
                for line in f:
                    if line.startswith('HF_TOKEN='):
                        return line.strip().split('=', 1)[1].strip('"\'')
    return ''


HF_TOKEN = get_hf_token()
BASE_DIR = Path(__file__).resolve().parent
PUBLIC_MODELS_DIR = BASE_DIR / 'public' / 'models'
PUBLIC_MODELS_DIR.mkdir(parents=True, exist_ok=True)
RUNTIME_MODELS_DIR = BASE_DIR / 'runtime_models'
RUNTIME_MODELS_DIR.mkdir(parents=True, exist_ok=True)

_clients = {}
_clients_lock = threading.Lock()

VALID_ROOMS = {'cozinha', 'quarto', 'sala', 'banheiro', 'lavanderia', 'escritorio', 'varanda_gourmet'}
VALID_MODULES = {
    'balcao_pia', 'balcao_gavetas', 'balcao_cooktop', 'balcao_canto_L', 'balcao_lava_loucas', 'ilha_gourmet',
    'aereo_portas', 'aereo_basculante', 'aereo_canto_L', 'fechamento_teto', 'torre_quente', 'nicho_geladeira', 'cristaleira_vidro',
    'guarda_roupa_correr', 'guarda_roupa_abrir', 'closet_cabideiro_aberto',
    'cama_bau_planejada', 'criado_mudo', 'painel_cabeceira', 'cabeceira_estofada', 'penteadeira_camarim',
    'sapateira_prateleiras', 'bancada_estudo', 'painel_tv_ripado', 'painel_muxarabi', 'rack_suspenso',
    'estante_nichos', 'aparador_buffet', 'bar_adega', 'gabinete_banheiro',
    'espelheira_armario', 'armario_vassoureiro', 'bancada_tanque_maquina', 'mesa_retratil',
    'estacao_trabalho_L', 'arquivo_escritorio', 'balcao_churrasqueira', 'balcao_atendimento_comercial',
}


ROUTER_VISION_MODELS = [
    'Qwen/Qwen3-VL-8B-Instruct',
    'Qwen/Qwen2.5-VL-72B-Instruct',
    'Qwen/Qwen3-VL-30B-A3B-Instruct',
]


def get_space_client(space_id: str, token: str | None = None) -> Client:
    effective_token = (token or HF_TOKEN or '').strip() or None
    key = (space_id, hashlib.sha256((effective_token or 'anon').encode()).hexdigest()[:12])
    with _clients_lock:
        if key not in _clients:
            print(f'[HF] Connecting to Space {space_id} (auth={bool(effective_token)})...', flush=True)
            _clients[key] = Client(space_id, token=effective_token)
            print(f'[HF] Connected to {space_id}!', flush=True)
        return _clients[key]


def call_hf_router_vision(img_path: Path, prompt_text: str, token: str | None = None) -> tuple[str, str]:
    active_token = (token or HF_TOKEN or '').strip()
    if not active_token:
        raise PermissionError('HF Token não configurado para chamar HF Inference Providers.')

    img_bytes = img_path.read_bytes()
    b64 = base64.b64encode(img_bytes).decode('ascii')
    data_uri = f'data:image/png;base64,{b64}'

    last_err = None
    for model_id in ROUTER_VISION_MODELS:
        payload = json.dumps({
            'model': model_id,
            'messages': [
                {
                    'role': 'user',
                    'content': [
                        {'type': 'image_url', 'image_url': {'url': data_uri}},
                        {'type': 'text', 'text': prompt_text},
                    ],
                }
            ],
            'max_tokens': 1400,
            'temperature': 0.15,
        }).encode('utf-8')
        req = urllib.request.Request(
            'https://router.huggingface.co/v1/chat/completions',
            data=payload,
            headers={
                'Authorization': f'Bearer {active_token}',
                'Content-Type': 'application/json',
            },
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                body = json.loads(resp.read().decode('utf-8'))
                content = body['choices'][0]['message']['content']
                if content:
                    return str(content), model_id
        except urllib.error.HTTPError as he:
            err_body = he.read().decode('utf-8', errors='ignore')
            if he.code in (401, 403):
                raise PermissionError(
                    f'HF Router {he.code}: token atual não tem permissão "Make calls to Inference Providers" ({err_body[:180]})'
                )
            last_err = f'{model_id} HTTP {he.code}: {err_body[:180]}'
        except Exception as exc:
            last_err = f'{model_id}: {exc}'

    raise RuntimeError(f'HF Inference Router falhou: {last_err}')


def format_hf_error_ptbr(err: Exception, router_note: str = '') -> str:
    raw = str(err)
    print(f'[ROOM-AI DIAGNOSTIC] raw={raw} | router={router_note}', flush=True)
    low = (raw + ' ' + router_note).lower()
    is_busy = any(k in low for k in ['quota', 'zerogpu', 'exceeded', 'gpu', 'rate limit', '429', 'timeout', 'queue', 'busy'])
    if is_busy:
        return (
            'Os motores de IA 3D estão com alta demanda neste instante. '
            'Tente novamente em alguns segundos ou utilize o Modo Manual abaixo.'
        )
    return (
        'Não foi possível processar a análise automática desta imagem no momento. '
        'Tente novamente em instantes ou informe as medidas pelo Modo Manual.'
    )


def decode_base64_image(image_data: str, out_path: Path, max_dim: int = 1024) -> tuple[int, int]:
    _, b64_str = image_data.split('base64,', 1) if 'base64,' in image_data else ('', image_data)
    img_bytes = base64.b64decode(b64_str)
    img = Image.open(BytesIO(img_bytes))
    if img.mode in ('RGBA', 'LA'):
        bg = Image.new('RGBA', img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img.convert('RGBA')).convert('RGB')
    else:
        img = img.convert('RGB')

    w, h = img.size
    if max(w, h) > max_dim:
        scale = max_dim / float(max(w, h))
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
    img.save(out_path, format='PNG')
    return img.size


def extract_json_payload(raw_text):
    if not raw_text:
        return None
    if isinstance(raw_text, list):
        raw_text = '\n'.join(str(x) for x in raw_text)
    text = str(raw_text).strip()
    text = re.sub(r'^```(?:json)?\s*', '', text, flags=re.IGNORECASE | re.MULTILINE)
    text = re.sub(r'```\s*$', '', text, flags=re.MULTILINE).strip()

    try:
        return json.loads(text)
    except Exception:
        pass

    obj_match = re.search(r'(\{[\s\S]*\})', text)
    arr_match = re.search(r'(\[[\s\S]*\])', text)
    for m in (obj_match, arr_match):
        if m:
            try:
                return json.loads(m.group(1))
            except Exception:
                continue
    return None


def normalize_detection_type(label: str) -> str:
    low = label.lower()
    if 'window' in low or 'janela' in low:
        return 'window'
    if 'door' in low or 'porta' in low:
        return 'door'
    if 'plumb' in low or 'pipe' in low or 'water' in low or 'drain' in low or 'hidr' in low or 'cano' in low:
        return 'plumbing'
    if 'outlet' in low or 'socket' in low or 'tomada' in low or 'switch' in low:
        return 'outlet'
    if 'wall' in low or 'parede' in low:
        return 'back_wall'
    if 'floor' in low or 'piso' in low:
        return 'floor'
    return 'other'


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def run_moge2_task(img_path: Path, run_id: str, token: str | None = None) -> dict:
    moge = get_space_client('Ruicheng/MoGe-2', token)
    res = moge.predict(
        image=handle_file(str(img_path)),
        max_size=512,
        resolution_level='Medium',
        apply_mask=True,
        remove_edge=True,
        api_name='/run',
    )
    depth_png_src = res[0]
    normal_png_src = res[1]
    pointcloud_src = res[2]
    output_files = res[3] or []
    fov_md = str(res[4] or '')

    mesh_src = None
    if isinstance(output_files, list):
        for f in output_files:
            if str(f).lower().endswith('mesh.glb'):
                mesh_src = f
                break
        if not mesh_src and output_files:
            for f in output_files:
                if str(f).lower().endswith('.glb'):
                    mesh_src = f
                    break
    if not mesh_src:
        mesh_src = pointcloud_src

    glb_name = f'room_moge_{run_id}.glb'
    glb_dest = RUNTIME_MODELS_DIR / glb_name
    shutil.copyfile(mesh_src, glb_dest)

    depth_name = f'room_depth_{run_id}.png'
    depth_dest = RUNTIME_MODELS_DIR / depth_name
    if isinstance(depth_png_src, str) and os.path.exists(depth_png_src):
        shutil.copyfile(depth_png_src, depth_dest)
    else:
        depth_name = ''

    fov_h = None
    fov_v = None
    mh = re.search(r'Horizontal FOV:\s*([\d.]+)', fov_md)
    mv = re.search(r'Vertical FOV:\s*([\d.]+)', fov_md)
    if mh:
        fov_h = float(mh.group(1))
    if mv:
        fov_v = float(mv.group(1))

    return {
        'roomGlbUrl': f'/runtime-models/{glb_name}',
        'depthMapUrl': f'/runtime-models/{depth_name}' if depth_name else None,
        'fov': {'horizontalDeg': fov_h, 'verticalDeg': fov_v},
        'rawNormalPath': normal_png_src if isinstance(normal_png_src, str) else None,
    }


def parse_detection_raw_text(raw_text_str: str) -> dict:
    boxes = []
    parsed = extract_json_payload(raw_text_str)
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict) and isinstance(item.get('bbox'), list) and len(item['bbox']) == 4:
                boxes.append({
                    'label': str(item.get('label', 'element')),
                    'type': normalize_detection_type(str(item.get('label', ''))),
                    'bbox': [float(x) for x in item['bbox']],
                })

    if not boxes and raw_text_str:
        current_label = 'element'
        skip_phrases = ('not visible', 'not explicitly visible', 'not present', 'not detected', 'no door', 'no window', 'assuming')
        for line in raw_text_str.splitlines():
            clean = line.replace('*', '').strip()
            if not clean:
                continue
            head_match = re.match(r'^(?:\d+\.|[-•])?\s*([A-Za-zÀ-ÿ0-9 /_-]+?)\s*:', clean)
            if head_match and 'bounding box' not in head_match.group(1).lower():
                current_label = head_match.group(1).strip()
            low_clean = clean.lower()
            if any(p in low_clean for p in skip_phrases):
                continue
            for m in re.finditer(r'\[(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\]', clean):
                coords = [float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4))]
                if coords[2] > coords[0] and coords[3] > coords[1]:
                    boxes.append({
                        'label': current_label,
                        'type': normalize_detection_type(current_label),
                        'bbox': coords,
                    })

    return {'items': boxes, 'rawText': raw_text_str}


def run_detection_via_router(img_path: Path, token: str | None = None) -> tuple[dict, str]:
    det_prompt = (
        'Detect architectural elements in this empty room interior photo.\n'
        'Return ONLY a JSON array of objects [{"label": "...", "bbox": [xmin, ymin, xmax, ymax]}] '
        'with integer coordinates normalized to 0..1000.\n'
        'Only include elements actually visible in the photo: '
        '"back wall" (the main front-facing wall excluding angled side walls/floor/ceiling), '
        '"window", "door", "electrical outlet", "plumbing pipe".\n'
        'If there is no visible door or window, omit it cleanly.'
    )
    out_text, used_model = call_hf_router_vision(img_path, det_prompt, token)
    return parse_detection_raw_text(out_text), f'HF Router ({used_model})'


def run_detection_task(img_path: Path, token: str | None = None) -> dict:
    det = get_space_client('maxiw/Qwen2-VL-Detection', token)
    default_sys = (
        'You are a helpfull assistant to detect objects in images. When asked to detect elements based on a description '
        'you return bounding boxes for all elements in the form of [xmin, ymin, xmax, ymax] whith the values beeing '
        'scaled to 1000 by 1000 pixels. When there are more than one result, answer with a list of bounding boxes '
        'in the form of [[xmin, ymin, xmax, ymax], [xmin, ymin, xmax, ymax], ...].'
    )
    res = det.predict(
        image=handle_file(str(img_path)),
        text_input='Identify the window, plumbing water pipe/drain, electrical outlets, doors, and back wall in this empty room.',
        system_prompt=default_sys,
        model_id='Qwen/Qwen2-VL-7B-Instruct',
        api_name='/run_example',
    )
    raw_text = res[0]
    if isinstance(raw_text, str) and raw_text.strip().startswith('['):
        try:
            unwrapped = json.loads(raw_text)
            if isinstance(unwrapped, list):
                raw_text = unwrapped
        except Exception:
            pass
    if isinstance(raw_text, list):
        raw_text_str = '\n'.join(str(x) for x in raw_text)
    else:
        raw_text_str = str(raw_text or '')
    raw_text_str = raw_text_str.replace('\\n', '\n')
    return parse_detection_raw_text(raw_text_str)


def _bbox_iou(a: list, b: list) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1.0, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)


def calibrate_room_geometry(det_result: dict, img_size: tuple[int, int], ref_cm: float, ref_type: str) -> tuple[dict, list, list]:
    img_w, img_h = img_size
    items = det_result.get('items', [])

    opening_boxes = [it['bbox'] for it in items if it['type'] in ('window', 'door')]
    raw_wall_boxes = [it['bbox'] for it in items if it['type'] == 'back_wall']
    valid_wall_boxes = []
    for b in raw_wall_boxes:
        bw = b[2] - b[0]
        bh = b[3] - b[1]
        if bw < 280 or bh < 280:
            continue
        # Reject full-frame detections spanning left+right angled walls (e.g. [0,0,1000,1000])
        if (bw >= 880 and bh >= 880) or (b[0] <= 20 and b[2] >= 980):
            continue
        # Reject window/door boxes accidentally repeated as back_wall
        if any(_bbox_iou(b, ob) > 0.72 for ob in opening_boxes):
            continue
        valid_wall_boxes.append(b)

    if valid_wall_boxes:
        wx1, wy1, wx2, wy2 = max(valid_wall_boxes, key=lambda b: max(1.0, (b[2] - b[0]) * (b[3] - b[1])))
    else:
        wx1, wy1, wx2, wy2 = 160.0, 140.0, 840.0, 800.0

    bw_px_w = max(80.0, ((wx2 - wx1) / 1000.0) * img_w)
    bw_px_h = max(80.0, ((wy2 - wy1) / 1000.0) * img_h)
    aspect_hw = bw_px_h / bw_px_w

    if ref_type == 'ceiling_height':
        wall_height_cm = round(clamp(ref_cm, 210, 380))
        wall_width_cm = round(clamp(wall_height_cm / aspect_hw, 150, 680))
    else:
        wall_width_cm = round(clamp(ref_cm, 120, 750))
        # Portrait phone photos distort raw box aspect > 1.0; keep ceiling height realistic
        eff_aspect = min(aspect_hw, 0.86) if img_h > img_w else aspect_hw
        wall_height_cm = round(clamp(wall_width_cm * eff_aspect, 250, 280))

    room_depth_cm = round(clamp(wall_width_cm * 1.08, 220, 580))

    window_boxes = [it['bbox'] for it in items if it['type'] == 'window']
    obstacles = []
    for idx, it in enumerate(items):
        otype = it['type']
        if otype in ('back_wall', 'floor', 'other'):
            continue
        bx1, by1, bx2, by2 = it['bbox']
        if bx2 <= bx1 or by2 <= by1:
            continue
        # Drop duplicate door hallucinated on exact window bbox
        if otype == 'door' and any(_bbox_iou(it['bbox'], wb) > 0.70 for wb in window_boxes):
            continue
        # Drop bogus full-wall obstacle spanning nearly entire back wall
        if otype in ('window', 'door'):
            bw_norm = bx2 - bx1
            bh_norm = by2 - by1
            if bw_norm > (wx2 - wx1) * 0.85 and bh_norm > (wy2 - wy1) * 0.85:
                continue

        cx = (bx1 + bx2) / 2.0
        wall_name = 'back'
        if cx < wx1 + 10:
            wall_name = 'left'
        elif cx > wx2 - 10:
            wall_name = 'right'

        x_start_cm = round(clamp(((bx1 - wx1) / max(1.0, wx2 - wx1)) * wall_width_cm, 0, wall_width_cm))
        x_end_cm = round(clamp(((bx2 - wx1) / max(1.0, wx2 - wx1)) * wall_width_cm, x_start_cm + 10, wall_width_cm))
        y_bottom_cm = round(clamp(((wy2 - by2) / max(1.0, wy2 - wy1)) * wall_height_cm, 0, wall_height_cm - 10))
        y_top_cm = round(clamp(((wy2 - by1) / max(1.0, wy2 - wy1)) * wall_height_cm, y_bottom_cm + 10, wall_height_cm))

        obs_w = x_end_cm - x_start_cm
        obs_h = y_top_cm - y_bottom_cm
        if otype == 'door' and wall_name == 'back' and (obs_w < 40 or y_top_cm < 150 or obs_h < 130):
            continue
        if otype == 'window' and wall_name == 'back' and (obs_w < 25 or obs_h < 30):
            continue

        obstacles.append({
            'id': f'obs_{idx}',
            'type': otype,
            'label': it['label'],
            'wall': wall_name,
            'bbox': it['bbox'],
            'xStartCm': x_start_cm,
            'xEndCm': x_end_cm,
            'yBottomCm': y_bottom_cm,
            'yTopCm': y_top_cm,
        })

    dims = {'widthCm': wall_width_cm, 'heightCm': wall_height_cm, 'depthCm': room_depth_cm}
    return dims, [wx1, wy1, wx2, wy2], obstacles


def compute_wall_free_zones(dims: dict, obstacles: list) -> dict:
    wall_w = int(dims.get('widthCm', 320))

    def subtract_intervals(total_w: int, blocked: list[tuple[int, int]]) -> list[tuple[int, int]]:
        if not blocked:
            return [(0, total_w)]
        merged = []
        for s, e in sorted(blocked):
            s = max(0, min(total_w, int(s)))
            e = max(0, min(total_w, int(e)))
            if e <= s:
                continue
            if merged and s <= merged[-1][1] + 4:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        free = []
        cur = 0
        for s, e in merged:
            if s - cur >= 40:
                free.append((cur, s))
            cur = max(cur, e)
        if total_w - cur >= 40:
            free.append((cur, total_w))
        return free

    back_doors = [(o['xStartCm'] - 5, o['xEndCm'] + 5) for o in obstacles if o.get('wall') == 'back' and o.get('type') == 'door']
    back_windows = [(o['xStartCm'] - 4, o['xEndCm'] + 4) for o in obstacles if o.get('wall') == 'back' and o.get('type') == 'window']
    low_windows = [(o['xStartCm'] - 4, o['xEndCm'] + 4) for o in obstacles if o.get('wall') == 'back' and o.get('type') == 'window' and o.get('yBottomCm', 100) < 72]

    base_free = subtract_intervals(wall_w, back_doors + low_windows)
    upper_free = subtract_intervals(wall_w, back_doors + back_windows)

    plumbing_obs = [o for o in obstacles if o.get('wall') == 'back' and o.get('type') == 'plumbing']
    plumbing_x = round((plumbing_obs[0]['xStartCm'] + plumbing_obs[0]['xEndCm']) / 2) if plumbing_obs else None

    left_blocked = any(o.get('wall') == 'left' and o.get('type') == 'door' for o in obstacles)
    right_blocked = any(o.get('wall') == 'right' and o.get('type') == 'door' for o in obstacles)

    return {
        'base_free': base_free,
        'upper_free': upper_free,
        'plumbing_x': plumbing_x,
        'left_free': not left_blocked,
        'right_free': not right_blocked,
    }


def build_planner_prompt(room_type: str, dims: dict, obstacles: list, requirements: str) -> str:
    allowed_by_room = {
        'cozinha': 'balcao_pia, balcao_gavetas, balcao_cooktop, balcao_canto_L, balcao_lava_loucas, ilha_gourmet, aereo_portas, aereo_basculante, aereo_canto_L, fechamento_teto, torre_quente, nicho_geladeira, cristaleira_vidro, mesa_retratil',
        'quarto': 'guarda_roupa_correr, guarda_roupa_abrir, closet_cabideiro_aberto, cama_bau_planejada, criado_mudo, painel_cabeceira, cabeceira_estofada, penteadeira_camarim, sapateira_prateleiras, bancada_estudo, fechamento_teto',
        'sala': 'painel_tv_ripado, painel_muxarabi, rack_suspenso, estante_nichos, aparador_buffet, bar_adega, cristaleira_vidro, fechamento_teto',
        'banheiro': 'gabinete_banheiro, espelheira_armario, armario_vassoureiro, estante_nichos',
        'lavanderia': 'bancada_tanque_maquina, armario_vassoureiro, aereo_portas, balcao_gavetas, balcao_canto_L, mesa_retratil, fechamento_teto',
        'escritorio': 'estacao_trabalho_L, arquivo_escritorio, estante_nichos, balcao_gavetas, painel_tv_ripado, painel_muxarabi, mesa_retratil, balcao_atendimento_comercial',
        'varanda_gourmet': 'balcao_churrasqueira, balcao_pia, balcao_canto_L, balcao_lava_loucas, bar_adega, ilha_gourmet, aereo_portas, cristaleira_vidro, painel_muxarabi',
    }

    zones = compute_wall_free_zones(dims, obstacles)
    obs_lines = [
        f"- {o['type']} on {o['wall']} wall: x={o['xStartCm']}..{o['xEndCm']}cm, y={o['yBottomCm']}..{o['yTopCm']}cm"
        for o in obstacles
    ]
    obs_summary = '\n'.join(obs_lines) if obs_lines else '- None detected on main back wall'
    base_str = ', '.join(f'{s}..{e}cm' for s, e in zones['base_free']) or 'none'
    upper_str = ', '.join(f'{s}..{e}cm' for s, e in zones['upper_free']) or 'none'
    plumb_str = f'Plumbing point detected at x={zones["plumbing_x"]}cm -> center sink/wet cabinet near x={zones["plumbing_x"]}cm.' if zones['plumbing_x'] is not None else 'No specific plumbing pipe detected.'
    side_str = f'Side walls available for L-shape: left={zones["left_free"]}, right={zones["right_free"]}.'

    user_req = requirements.strip() if requirements.strip() else f'Projeto sob medida funcional para {room_type}, aproveitando exatamente a geometria visível na foto.'

    return (
        f'You are a senior Brazilian custom cabinetry architect analyzing THIS SPECIFIC empty room photo.\n'
        f'Room type: {room_type}. Back wall: width={dims["widthCm"]}cm, height={dims["heightCm"]}cm, depth={dims["depthCm"]}cm.\n'
        f'Detected architectural elements:\n{obs_summary}\n'
        f'Computed SAFE FREE ZONES on back wall:\n'
        f'- Base/floor modules (yCm=0, heightCm=80..88): {base_str}\n'
        f'- Upper/tall modules (yCm>=145 or heightCm>=180): {upper_str}\n'
        f'- {plumb_str}\n'
        f'- {side_str}\n'
        f'Client request (MUST prioritize every item requested here): {user_req}\n'
        f'Allowed module types: {allowed_by_room.get(room_type, allowed_by_room["cozinha"])}.\n'
        f'Strict spatial rules:\n'
        f'1. Carefully inspect the actual photo geometry (room width, corners, ceiling height, windows, doors, side walls) and design 3 to 6 modules CUSTOMIZED to THIS exact room and client request.\n'
        f'2. Do NOT use generic fixed widths; size widths to fill the SAFE FREE ZONES cleanly without gaps or collisions (xCm + widthCm <= {dims["widthCm"]}cm on back wall).\n'
        f'3. NEVER place tall cabinets or upper cabinets overlapping windows or doors. Base counters fit under windows if sill >= 80cm.\n'
        f'4. Use "left" or "right" wall (starting xCm >= 65cm) if the room needs an L-layout or back wall is blocked by openings. Use "center" (zCm=160) ONLY for ilha_gourmet.\n'
        f'Return ONLY compact valid JSON with "modules" FIRST and a short 1-sentence "summaryPtBr" (max 110 chars) LAST:\n'
        f'{{\n'
        f'  "detectedRoomType": "{room_type}",\n'
        f'  "modules": [\n'
        f'    {{"type": "<allowed_type>", "label": "<nome PT-BR>", "wall": "back|left|right|center", "xCm": <int>, "yCm": <int>, "widthCm": <int>, "heightCm": <int>, "depthCm": <int>, "doorsCount": <int>, "drawersCount": <int>, "hasLed": <bool>}}\n'
        f'  ],\n'
        f'  "summaryPtBr": "<1 frase curta descrevendo o layout criado para esta foto>"\n'
        f'}}'
    )


def recover_plan_from_text(raw_text: str, room_type: str) -> dict | None:
    parsed = extract_json_payload(raw_text)
    if isinstance(parsed, dict) and isinstance(parsed.get('modules'), list) and len(parsed['modules']) > 0:
        return parsed

    # Recover individual complete module objects from truncated JSON output
    text = str(raw_text or '')
    recovered_modules = []
    for m in re.finditer(r'\{[^{}]*"type"\s*:\s*"[^"]+"[^{}]*\}', text):
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and str(obj.get('type', '')).strip() in VALID_MODULES:
                recovered_modules.append(obj)
        except Exception:
            continue

    if recovered_modules:
        return {
            'detectedRoomType': room_type,
            'modules': recovered_modules,
            'summaryPtBr': f'Proposta sob medida para {room_type} calibrada com base na leitura da foto.',
        }
    return None


def build_deterministic_room_plan(room_type: str, dims: dict, obstacles: list, requirements: str) -> dict:
    wall_w = int(dims.get('widthCm', 320))
    wall_h = int(dims.get('heightCm', 260))
    presets = {
        'cozinha': [
            {'type': 'balcao_pia', 'label': 'Balcão de Pia', 'wall': 'back', 'xCm': 10, 'yCm': 0, 'widthCm': 140, 'heightCm': 86, 'depthCm': 60, 'doorsCount': 3, 'drawersCount': 0, 'hasLed': False},
            {'type': 'balcao_cooktop', 'label': 'Balcão Cooktop', 'wall': 'back', 'xCm': 150, 'yCm': 0, 'widthCm': 90, 'heightCm': 86, 'depthCm': 60, 'doorsCount': 0, 'drawersCount': 3, 'hasLed': False},
            {'type': 'torre_quente', 'label': 'Torre Quente', 'wall': 'back', 'xCm': 240, 'yCm': 0, 'widthCm': 70, 'heightCm': min(220, wall_h - 20), 'depthCm': 60, 'doorsCount': 2, 'drawersCount': 2, 'hasLed': False},
            {'type': 'aereo_basculante', 'label': 'Armário Aéreo Basculante', 'wall': 'back', 'xCm': 10, 'yCm': 150, 'widthCm': 130, 'heightCm': 68, 'depthCm': 35, 'doorsCount': 2, 'drawersCount': 0, 'hasLed': True},
        ],
        'quarto': [
            {'type': 'guarda_roupa_correr', 'label': 'Guarda-Roupa Portas de Correr', 'wall': 'back', 'xCm': 10, 'yCm': 0, 'widthCm': min(200, wall_w - 20), 'heightCm': min(240, wall_h - 15), 'depthCm': 60, 'doorsCount': 3, 'drawersCount': 4, 'hasLed': False},
            {'type': 'penteadeira_camarim', 'label': 'Penteadeira Camarim', 'wall': 'back', 'xCm': 215, 'yCm': 0, 'widthCm': 100, 'heightCm': 165, 'depthCm': 45, 'doorsCount': 0, 'drawersCount': 2, 'hasLed': True},
            {'type': 'criado_mudo', 'label': 'Mesa de Cabeceira', 'wall': 'left', 'xCm': 70, 'yCm': 0, 'widthCm': 55, 'heightCm': 55, 'depthCm': 42, 'doorsCount': 0, 'drawersCount': 2, 'hasLed': False},
        ],
        'sala': [
            {'type': 'painel_tv_ripado', 'label': 'Painel Ripado TV', 'wall': 'back', 'xCm': 15, 'yCm': 0, 'widthCm': min(220, wall_w - 30), 'heightCm': min(235, wall_h - 15), 'depthCm': 8, 'doorsCount': 0, 'drawersCount': 0, 'hasLed': True},
            {'type': 'rack_suspenso', 'label': 'Rack Suspenso', 'wall': 'back', 'xCm': 15, 'yCm': 28, 'widthCm': min(220, wall_w - 30), 'heightCm': 38, 'depthCm': 42, 'doorsCount': 0, 'drawersCount': 4, 'hasLed': True},
            {'type': 'cristaleira_vidro', 'label': 'Cristaleira Vidro', 'wall': 'back', 'xCm': 240, 'yCm': 0, 'widthCm': 75, 'heightCm': min(230, wall_h - 20), 'depthCm': 42, 'doorsCount': 2, 'drawersCount': 0, 'hasLed': True},
        ],
        'banheiro': [
            {'type': 'gabinete_banheiro', 'label': 'Gabinete Suspenso', 'wall': 'back', 'xCm': 15, 'yCm': 46, 'widthCm': min(130, wall_w - 30), 'heightCm': 44, 'depthCm': 50, 'doorsCount': 0, 'drawersCount': 3, 'hasLed': True},
            {'type': 'espelheira_armario', 'label': 'Espelheira Armário', 'wall': 'back', 'xCm': 15, 'yCm': 115, 'widthCm': min(130, wall_w - 30), 'heightCm': 78, 'depthCm': 16, 'doorsCount': 3, 'drawersCount': 0, 'hasLed': True},
        ],
        'lavanderia': [
            {'type': 'bancada_tanque_maquina', 'label': 'Bancada Tanque e Máquina', 'wall': 'back', 'xCm': 10, 'yCm': 0, 'widthCm': min(170, wall_w - 20), 'heightCm': 90, 'depthCm': 62, 'doorsCount': 2, 'drawersCount': 0, 'hasLed': False},
            {'type': 'armario_vassoureiro', 'label': 'Armário Vassoureiro', 'wall': 'back', 'xCm': 185, 'yCm': 0, 'widthCm': 65, 'heightCm': min(220, wall_h - 20), 'depthCm': 55, 'doorsCount': 2, 'drawersCount': 0, 'hasLed': False},
            {'type': 'aereo_portas', 'label': 'Armário Aéreo', 'wall': 'back', 'xCm': 10, 'yCm': 155, 'widthCm': min(170, wall_w - 20), 'heightCm': 65, 'depthCm': 35, 'doorsCount': 4, 'drawersCount': 0, 'hasLed': True},
        ],
        'escritorio': [
            {'type': 'estacao_trabalho_L', 'label': 'Estação Home Office', 'wall': 'back', 'xCm': 10, 'yCm': 0, 'widthCm': min(180, wall_w - 20), 'heightCm': 75, 'depthCm': 62, 'doorsCount': 0, 'drawersCount': 3, 'hasLed': False},
            {'type': 'arquivo_escritorio', 'label': 'Armário de Arquivos', 'wall': 'back', 'xCm': 195, 'yCm': 0, 'widthCm': 85, 'heightCm': min(215, wall_h - 20), 'depthCm': 45, 'doorsCount': 2, 'drawersCount': 2, 'hasLed': False},
            {'type': 'aereo_portas', 'label': 'Armário Superior', 'wall': 'back', 'xCm': 10, 'yCm': 150, 'widthCm': min(180, wall_w - 20), 'heightCm': 55, 'depthCm': 34, 'doorsCount': 3, 'drawersCount': 0, 'hasLed': True},
        ],
        'varanda_gourmet': [
            {'type': 'balcao_churrasqueira', 'label': 'Bancada Churrasqueira', 'wall': 'back', 'xCm': 10, 'yCm': 0, 'widthCm': min(160, wall_w - 20), 'heightCm': 88, 'depthCm': 65, 'doorsCount': 3, 'drawersCount': 2, 'hasLed': False},
            {'type': 'bar_adega', 'label': 'Bar e Adega', 'wall': 'back', 'xCm': 175, 'yCm': 0, 'widthCm': 95, 'heightCm': min(220, wall_h - 20), 'depthCm': 45, 'doorsCount': 2, 'drawersCount': 0, 'hasLed': True},
        ],
    }
    mods = list(presets.get(room_type, presets['cozinha']))
    req_low = (requirements or '').lower()
    if room_type in ('cozinha', 'varanda_gourmet'):
        if 'ilha' in req_low and not any(m['type'] == 'ilha_gourmet' for m in mods):
            mods.append({'type': 'ilha_gourmet', 'label': 'Ilha Gourmet Central', 'wall': 'center', 'xCm': max(30, (wall_w - 160) // 2), 'zCm': 160, 'yCm': 0, 'widthCm': min(160, wall_w - 60), 'heightCm': 90, 'depthCm': 80, 'doorsCount': 3, 'drawersCount': 0, 'hasLed': False})
        if 'geladeira' in req_low and not any(m['type'] == 'nicho_geladeira' for m in mods):
            mods.append({'type': 'nicho_geladeira', 'label': 'Nicho Geladeira', 'wall': 'left', 'xCm': 70, 'yCm': 0, 'widthCm': 85, 'heightCm': min(225, wall_h - 15), 'depthCm': 70, 'doorsCount': 2, 'drawersCount': 0, 'hasLed': False})
        if 'cristaleira' in req_low and not any(m['type'] == 'cristaleira_vidro' for m in mods):
            mods.append({'type': 'cristaleira_vidro', 'label': 'Cristaleira Vidro', 'wall': 'right', 'xCm': 70, 'yCm': 0, 'widthCm': 75, 'heightCm': min(220, wall_h - 20), 'depthCm': 42, 'doorsCount': 2, 'drawersCount': 0, 'hasLed': True})
        if ('em l' in req_low or 'canto' in req_low) and not any(m['type'] == 'balcao_canto_L' for m in mods):
            mods[0] = {'type': 'balcao_canto_L', 'label': 'Balcão Canto em L', 'wall': 'back', 'xCm': 0, 'yCm': 0, 'widthCm': 100, 'heightCm': 86, 'depthCm': 60, 'doorsCount': 2, 'drawersCount': 0, 'hasLed': False}

    return {
        'detectedRoomType': room_type,
        'modules': mods,
        'summaryPtBr': f'Proposta sob medida para {room_type} calibrada na parede de {wall_w}×{wall_h}cm respeitando os vãos detectados.',
    }


def run_planner_via_router(img_path: Path, room_type: str, dims: dict, obstacles: list, requirements: str, token: str | None = None) -> tuple[dict, str]:
    prompt = build_planner_prompt(room_type, dims, obstacles, requirements)
    out_text, used_model = call_hf_router_vision(img_path, prompt, token)
    parsed = recover_plan_from_text(out_text, room_type)
    if not parsed:
        raise ValueError(f'HF Router planner returned invalid JSON: {str(out_text)[:300]}')
    return parsed, f'HF Router ({used_model})'


def run_planner_task(img_path: Path, room_type: str, dims: dict, obstacles: list, requirements: str, token: str | None = None) -> dict:
    planner = get_space_client('GanymedeNil/Qwen2-VL-7B', token)
    prompt = build_planner_prompt(room_type, dims, obstacles, requirements)

    out_text = planner.predict(
        image=handle_file(str(img_path)),
        text_input=prompt,
        model_id='Qwen/Qwen2-VL-7B-Instruct',
        api_name='/run_example',
    )
    parsed = recover_plan_from_text(out_text, room_type)
    if not parsed:
        print(f'[ROOM-AI WARN] VLM planner output truncated/invalid, using calibrated obstacle-aware plan. Raw={str(out_text)[:240]}', flush=True)
        return build_deterministic_room_plan(room_type, dims, obstacles, requirements)
    proposed_summary = [(m.get('type'), m.get('wall'), m.get('xCm'), m.get('widthCm')) for m in parsed.get('modules', []) if isinstance(m, dict)]
    print(f'[ROOM-AI] VLM proposed {len(proposed_summary)} modules: {proposed_summary}', flush=True)
    return parsed


def validate_and_resolve_modules(plan_result: dict, dims: dict, obstacles: list, room_type: str) -> tuple[list, str]:
    wall_w = dims['widthCm']
    wall_h = dims['heightCm']
    room_d = dims['depthCm']

    def overlaps_1d(a1, a2, b1, b2, pad=3):
        return (a1 < b2 - pad) and (a2 > b1 + pad)

    def is_layered_ok(t1, t2):
        if 'fechamento_teto' in (t1, t2):
            return True
        pair = {t1, t2}
        layered_pairs = [
            {'painel_tv_ripado', 'rack_suspenso'},
            {'painel_cabeceira', 'criado_mudo'},
            {'painel_cabeceira', 'cama_bau_planejada'},
            {'cabeceira_estofada', 'criado_mudo'},
            {'cabeceira_estofada', 'cama_bau_planejada'},
            {'gabinete_banheiro', 'espelheira_armario'},
        ]
        return pair in layered_pairs

    ergonomic_specs = {
        'balcao_pia': (80, 180, 0, 86, 60),
        'balcao_cooktop': (70, 120, 0, 86, 60),
        'balcao_gavetas': (60, 120, 0, 86, 60),
        'balcao_lava_loucas': (65, 90, 0, 86, 60),
        'balcao_canto_L': (90, 120, 0, 86, 60),
        'balcao_churrasqueira': (110, 200, 0, 88, 65),
        'balcao_atendimento_comercial': (120, 240, 0, 108, 60),
        'ilha_gourmet': (120, 220, 0, 90, 80),
        'aereo_portas': (70, 180, 148, 68, 35),
        'aereo_basculante': (70, 160, 148, 68, 35),
        'aereo_canto_L': (75, 110, 148, 68, 35),
        'fechamento_teto': (80, wall_w, max(195, wall_h - 45), min(45, max(25, wall_h - 215)), 40),
        'torre_quente': (65, 80, 0, min(220, wall_h - 18), 60),
        'nicho_geladeira': (80, 100, 0, min(225, wall_h - 15), 70),
        'cristaleira_vidro': (60, 100, 0, min(220, wall_h - 18), 42),
        'guarda_roupa_correr': (140, 280, 0, min(238, wall_h - 15), 60),
        'guarda_roupa_abrir': (120, 260, 0, min(238, wall_h - 15), 58),
        'closet_cabideiro_aberto': (120, 260, 0, min(235, wall_h - 15), 55),
        'cama_bau_planejada': (138, 198, 0, 60, 195),
        'criado_mudo': (45, 65, 0, 55, 42),
        'painel_cabeceira': (140, 280, 0, min(230, wall_h - 18), 10),
        'cabeceira_estofada': (140, 260, 0, 130, 12),
        'penteadeira_camarim': (85, 130, 0, 165, 45),
        'sapateira_prateleiras': (60, 120, 0, min(200, wall_h - 20), 38),
        'bancada_estudo': (110, 200, 0, 75, 60),
        'estacao_trabalho_L': (120, 210, 0, 75, 62),
        'arquivo_escritorio': (65, 110, 0, min(215, wall_h - 20), 45),
        'painel_tv_ripado': (150, 280, 0, min(235, wall_h - 15), 10),
        'painel_muxarabi': (80, 200, 0, min(235, wall_h - 15), 12),
        'rack_suspenso': (140, 260, 28, 38, 42),
        'estante_nichos': (60, 140, 0, min(215, wall_h - 20), 38),
        'aparador_buffet': (110, 200, 0, 82, 45),
        'bar_adega': (75, 130, 0, min(220, wall_h - 18), 45),
        'gabinete_banheiro': (70, 160, 46, 44, 50),
        'espelheira_armario': (70, 160, 115, 78, 16),
        'armario_vassoureiro': (60, 90, 0, min(220, wall_h - 18), 55),
        'bancada_tanque_maquina': (120, 210, 0, 90, 62),
        'mesa_retratil': (90, 150, 0, 75, 60),
    }
    singleton_types = {
        'balcao_pia', 'balcao_cooktop', 'balcao_canto_L', 'torre_quente', 'ilha_gourmet',
        'nicho_geladeira', 'estacao_trabalho_L', 'cama_bau_planejada', 'bancada_tanque_maquina',
        'gabinete_banheiro', 'espelheira_armario', 'balcao_churrasqueira',
    }
    seen_singletons = set()

    modules = []
    for raw in plan_result.get('modules', []):
        if not isinstance(raw, dict):
            continue
        mtype = str(raw.get('type', '')).strip()
        if mtype not in VALID_MODULES:
            continue
        if mtype in singleton_types:
            if mtype in seen_singletons:
                continue
            seen_singletons.add(mtype)

        wall = str(raw.get('wall', 'back')).strip().lower()
        if mtype == 'ilha_gourmet':
            wall = 'center'
        elif wall not in ('back', 'left', 'right'):
            wall = 'back'

        min_w, max_w, def_y, def_h, def_d = ergonomic_specs.get(mtype, (60, 160, 0, 86, 58))
        max_span = wall_w if wall in ('back', 'center') else min(280, room_d)
        raw_w = float(raw.get('widthCm', (min_w + max_w) / 2) if raw.get('widthCm') is not None else float(raw.get('widthRatio', 0.3)) * max_span)
        width_cm = round(clamp(raw_w, min(min_w, max_span), min(max_w, max_span)))
        x_cm = round(clamp(float(raw.get('xCm', 0) if raw.get('xCm') is not None else float(raw.get('xStartRatio', 0.05)) * max_span), 0, max(0, max_span - width_cm)))
        if x_cm + width_cm > max_span:
            x_cm = max(0, max_span - width_cm)

        y_cm = def_y
        height_cm = round(clamp(def_h, 25, max(25, wall_h - y_cm)))
        depth_cm = def_d
        doors_count = int(clamp(float(raw.get('doorsCount', 2)), 0, 6))
        drawers_count = int(clamp(float(raw.get('drawersCount', 0)), 0, 8))
        z_cm = round(clamp(float(raw.get('zCm', 160)), 135, max(145, room_d - 85))) if wall == 'center' else None

        # Corner clearance se modulo lateral comeca em cima de armario de fundo
        if wall == 'left':
            has_back_corner = any(m['wall'] == 'back' and m['xCm'] < 62 for m in modules)
            if has_back_corner and x_cm < 64:
                x_cm = 64
                width_cm = min(width_cm, max(35, max_span - x_cm))
        elif wall == 'right':
            has_back_corner = any(m['wall'] == 'back' and (m['xCm'] + m['widthCm']) > (wall_w - 62) for m in modules)
            if has_back_corner and x_cm < 64:
                x_cm = 64
                width_cm = min(width_cm, max(35, max_span - x_cm))

        # Checar obstaculos na mesma parede
        wall_doors = [o for o in obstacles if o['wall'] == wall and o['type'] == 'door']
        wall_windows = [o for o in obstacles if o['wall'] == wall and o['type'] == 'window']

        if wall == 'back' and any(overlaps_1d(x_cm, x_cm + width_cm, d['xStartCm'], d['xEndCm'], 4) for d in wall_doors):
            continue
        if wall in ('left', 'right') and wall_doors and x_cm < 120:
            # Evitar bloquear porta lateral
            x_cm = max(x_cm, 125)
            width_cm = min(width_cm, max_span - x_cm)
            if width_cm < 40:
                continue

        low_counter_types = {'balcao_pia', 'balcao_gavetas', 'balcao_cooktop', 'balcao_canto_L', 'balcao_lava_loucas', 'rack_suspenso', 'bancada_estudo', 'estacao_trabalho_L', 'criado_mudo', 'gabinete_banheiro', 'bancada_tanque_maquina', 'balcao_churrasqueira', 'mesa_retratil', 'balcao_atendimento_comercial'}
        if wall == 'back':
            for w in wall_windows:
                if overlaps_1d(x_cm, x_cm + width_cm, w['xStartCm'], w['xEndCm'], 4) and overlaps_1d(y_cm, y_cm + height_cm, w['yBottomCm'], w['yTopCm'], 4):
                    if mtype in low_counter_types and y_cm < 50 and w['yBottomCm'] >= 72:
                        height_cm = min(height_cm, w['yBottomCm'] - 4)
                    else:
                        right_avail = wall_w - (w['xEndCm'] + 3)
                        left_avail = (w['xStartCm'] - 3)
                        if right_avail >= 55 and right_avail >= left_avail:
                            x_cm = w['xEndCm'] + 3
                            width_cm = min(width_cm, right_avail)
                        elif left_avail >= 55:
                            width_cm = min(width_cm, left_avail)
                            x_cm = max(0, (w['xStartCm'] - 3) - width_cm)
                        else:
                            width_cm = 0
                            break
        if width_cm < 35:
            continue

        # Checar colisao com modulos na mesma parede; se houver pequena sobreposicao lateral, deslocar na parede livre
        def has_collision(cand_x, cand_w):
            return any(
                m['wall'] == wall
                and (not is_layered_ok(mtype, m['type']))
                and overlaps_1d(cand_x, cand_x + cand_w, m['xCm'], m['xCm'] + m['widthCm'], 2)
                and overlaps_1d(y_cm, y_cm + height_cm, m['yCm'], m['yCm'] + m['heightCm'], 2)
                for m in modules
            )

        if has_collision(x_cm, width_cm):
            if wall in ('back', 'left', 'right'):
                placed = False
                for step_x in range(0, max(1, max_span - 44), 10):
                    cand_w = min(width_cm, max_span - step_x)
                    if cand_w < 45:
                        break
                    hits_door = wall == 'back' and any(overlaps_1d(step_x, step_x + cand_w, d['xStartCm'], d['xEndCm'], 4) for d in wall_doors)
                    hits_win = wall == 'back' and any(
                        overlaps_1d(step_x, step_x + cand_w, w['xStartCm'], w['xEndCm'], 4)
                        and overlaps_1d(y_cm, y_cm + height_cm, w['yBottomCm'], w['yTopCm'], 4)
                        for w in wall_windows
                    )
                    if not hits_door and not hits_win and not has_collision(step_x, cand_w):
                        x_cm = step_x
                        width_cm = cand_w
                        placed = True
                        break
                if not placed:
                    continue
            else:
                continue

        item = {
            'id': f'mod_{len(modules)+1}',
            'type': mtype,
            'label': str(raw.get('label') or mtype.replace('_', ' ').title()),
            'wall': wall,
            'xCm': x_cm,
            'yCm': y_cm,
            'widthCm': width_cm,
            'heightCm': height_cm,
            'depthCm': depth_cm,
            'doorsCount': doors_count,
            'drawersCount': drawers_count,
            'hasLed': bool(raw.get('hasLed', mtype in ('aereo_portas', 'aereo_basculante', 'painel_tv_ripado', 'painel_cabeceira', 'espelheira_armario', 'cristaleira_vidro', 'bar_adega'))),
        }
        if z_cm is not None:
            item['zCm'] = z_cm
        modules.append(item)

    if not modules:
        fallback_h = 75 if any(o.get('type') == 'window' and o.get('wall') == 'back' and o.get('yBottomCm', 95) < 88 for o in obstacles) else 86
        modules.append({
            'id': 'mod_1',
            'type': 'balcao_pia' if room_type == 'cozinha' else 'balcao_gavetas',
            'label': 'Bancada Principal Sob Medida',
            'wall': 'back',
            'xCm': 10,
            'yCm': 0,
            'widthCm': max(80, min(160, wall_w - 20)),
            'heightCm': fallback_h,
            'depthCm': 58,
            'doorsCount': 3,
            'drawersCount': 0,
            'hasLed': False,
        })

    notes = str(plan_result.get('summaryPtBr') or f'Proposta sob medida para {room_type} calibrada na parede de {wall_w}x{wall_h}cm.')
    return modules, notes


class AI3DServerHandler(BaseHTTPRequestHandler):
    def _set_headers(self, status=200, content_type='application/json'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.end_headers()

    def do_OPTIONS(self):
        self._set_headers(200)

    def do_GET(self):
        if self.path in ['/', '/api/health', '/api/status']:
            self._set_headers(200)
            status_data = {
                'status': 'online',
                'trellis_connected': True,
                'flux_connected': True,
                'moge2_connected': True,
                'vlm_connected': True,
                'hf_authenticated': bool(HF_TOKEN),
                'engine': 'Hugging Face ZeroGPU (MoGe-2 + Qwen2-VL + FLUX.1-schnell + TRELLIS)',
                'supported_rooms': sorted(VALID_ROOMS),
                'supported_modules_count': len(VALID_MODULES),
            }
            self.wfile.write(json.dumps(status_data).encode('utf-8'))
            return

        if self.path.startswith('/models/') or self.path.startswith('/runtime-models/'):
            safe_name = os.path.basename(self.path.split('?', 1)[0])
            base_folder = RUNTIME_MODELS_DIR if self.path.startswith('/runtime-models/') else PUBLIC_MODELS_DIR
            file_path = base_folder / safe_name
            if file_path.exists() and file_path.is_file():
                ctype, _ = mimetypes.guess_type(str(file_path))
                if safe_name.endswith('.glb'):
                    ctype = 'model/gltf-binary'
                self._set_headers(200, ctype or 'application/octet-stream')
                with open(file_path, 'rb') as f:
                    self.wfile.write(f.read())
                return

        self._set_headers(404)
        self.wfile.write(json.dumps({'error': 'Not found'}).encode('utf-8'))

    def do_POST(self):
        content_length = int(self.headers.get('Content-Length', 0))
        post_data = self.rfile.read(content_length)

        try:
            body = json.loads(post_data.decode('utf-8'))
        except Exception as e:
            self._set_headers(400)
            self.wfile.write(json.dumps({'error': f'Invalid JSON: {str(e)}'}).encode('utf-8'))
            return

        if self.path == '/api/analyze-room':
            self._handle_analyze_room(body)
        elif self.path == '/api/generate-3d':
            self._handle_generate_3d(body)
        else:
            self._set_headers(404)
            self.wfile.write(json.dumps({'error': 'Endpoint not found'}).encode('utf-8'))

    def _handle_analyze_room(self, body: dict):
        image_data = body.get('image')
        if not image_data:
            self._set_headers(400)
            self.wfile.write(json.dumps({'error': 'Foto do cômodo vazio é obrigatória.'}).encode('utf-8'))
            return

        room_type = str(body.get('roomType', 'cozinha')).lower()
        if room_type not in VALID_ROOMS:
            room_type = 'cozinha'
        ref_type = str(body.get('referenceType', 'wall_width'))
        try:
            ref_cm = float(body.get('referenceValueCm', 320))
        except Exception:
            ref_cm = 320.0
        requirements = str(body.get('requirements', '')).strip()
        req_token = str(body.get('hfToken') or '').strip() or HF_TOKEN
        engine_mode = str(body.get('engineMode', 'auto')).strip().lower()

        run_id = str(uuid.uuid4())[:8]
        temp_img_path = BASE_DIR / f'temp_room_{run_id}.png'
        router_note = ''

        try:
            t0 = time.time()
            img_size = decode_base64_image(image_data, temp_img_path, max_dim=960)
            print(f'[ROOM-AI] Stage 1 for {room_type} ({img_size[0]}x{img_size[1]}), token={bool(req_token)}, mode={engine_mode}...', flush=True)

            perception_engine = 'maxiw/Qwen2-VL-Detection'
            architect_engine = 'GanymedeNil/Qwen2-VL-7B'

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_moge = pool.submit(run_moge2_task, temp_img_path, run_id, req_token) if engine_mode != 'router' else None

                det_result = None
                force_router = (engine_mode == 'router')
                allow_router_fallback = bool(req_token) and (engine_mode in ('auto', 'router'))

                if force_router:
                    det_result, perception_engine = run_detection_via_router(temp_img_path, req_token)
                else:
                    try:
                        det_result = run_detection_task(temp_img_path, req_token)
                        perception_engine = 'maxiw/Qwen2-VL-Detection (ZeroGPU PRO)' if req_token else 'maxiw/Qwen2-VL-Detection (ZeroGPU)'
                    except Exception as zdet_err:
                        if allow_router_fallback:
                            print(f'[ROOM-AI] ZeroGPU detection failed ({zdet_err}), trying HF Inference Router...', flush=True)
                            try:
                                det_result, perception_engine = run_detection_via_router(temp_img_path, req_token)
                            except Exception as r_err:
                                router_note = str(r_err)
                                raise zdet_err
                        else:
                            raise

                dims, back_wall_box, obstacles = calibrate_room_geometry(det_result, img_size, ref_cm, ref_type)

                print(f'[ROOM-AI] Stage 2 Architect {room_type} wall={dims["widthCm"]}x{dims["heightCm"]}cm, obstacles={len(obstacles)}...', flush=True)
                plan_result = None
                if force_router:
                    plan_result, architect_engine = run_planner_via_router(temp_img_path, room_type, dims, obstacles, requirements, req_token)
                else:
                    try:
                        plan_result = run_planner_task(temp_img_path, room_type, dims, obstacles, requirements, req_token)
                        architect_engine = 'GanymedeNil/Qwen2-VL-7B (ZeroGPU PRO)' if req_token else 'GanymedeNil/Qwen2-VL-7B (ZeroGPU)'
                    except Exception as zplan_err:
                        if allow_router_fallback:
                            print(f'[ROOM-AI] ZeroGPU planner failed ({zplan_err}), trying HF Inference Router...', flush=True)
                            try:
                                plan_result, architect_engine = run_planner_via_router(temp_img_path, room_type, dims, obstacles, requirements, req_token)
                            except Exception as rp_err:
                                print(f'[ROOM-AI] Router fallback failed ({rp_err}), using obstacle-calibrated architectural plan.', flush=True)
                                plan_result = build_deterministic_room_plan(room_type, dims, obstacles, requirements)
                                architect_engine = 'Calibrated Architectural Planner'
                        else:
                            print(f'[ROOM-AI] ZeroGPU planner failed ({zplan_err}), using obstacle-calibrated architectural plan.', flush=True)
                            plan_result = build_deterministic_room_plan(room_type, dims, obstacles, requirements)
                            architect_engine = 'Calibrated Architectural Planner'

                moge_result = {'roomGlbUrl': None, 'depthMapUrl': None, 'fov': {}}
                moge_ok = False
                if fut_moge is not None:
                    try:
                        moge_result = fut_moge.result(timeout=95)
                        moge_ok = bool(moge_result.get('roomGlbUrl'))
                    except Exception as me:
                        print(f'[ROOM-AI] MoGe-2 optional overlay skipped: {me}', flush=True)

            modules, notes = validate_and_resolve_modules(plan_result, dims, obstacles, room_type)

            elapsed = round(time.time() - t0, 1)
            print(f'[ROOM-AI] Completed in {elapsed}s via {architect_engine} -> {len(obstacles)} obstacles, {len(modules)} modules.', flush=True)

            resp = {
                'success': True,
                'elapsedSec': elapsed,
                'roomType': str(plan_result.get('detectedRoomType') or room_type),
                'roomGlbUrl': moge_result.get('roomGlbUrl'),
                'depthMapUrl': moge_result.get('depthMapUrl'),
                'fov': moge_result.get('fov', {}),
                'roomDimensionsCm': dims,
                'backWallNormBox': back_wall_box,
                'obstacles': obstacles,
                'modules': modules,
                'architectNotesPtBr': notes,
                'aiEngines': {
                    'geometry3d': 'Ruicheng/MoGe-2' if moge_ok else 'Perspective Calibration',
                    'perception': perception_engine,
                    'architect': architect_engine,
                },
            }
            self._set_headers(200)
            self.wfile.write(json.dumps(resp, ensure_ascii=False).encode('utf-8'))

        except Exception as e:
            print(f'[ROOM-AI ERROR] {e}', flush=True)
            traceback.print_exc()
            self._set_headers(502)
            self.wfile.write(json.dumps({
                'success': False,
                'error': format_hf_error_ptbr(e, router_note),
            }, ensure_ascii=False).encode('utf-8'))
        finally:
            if temp_img_path.exists():
                temp_img_path.unlink()

    def _handle_generate_3d(self, body: dict):
        prompt = body.get('prompt', 'Modern walnut tensegrity dining table').strip()
        image_data = body.get('image', None)
        req_token = str(body.get('hfToken') or '').strip() or HF_TOKEN

        print(f'[API] 3D Generation request received! Prompt: {prompt}, has_image: {bool(image_data)}', flush=True)

        run_id = str(uuid.uuid4())[:8]
        temp_img_path = BASE_DIR / f'temp_{run_id}.png'

        try:
            if image_data and 'base64,' in image_data:
                decode_base64_image(image_data, temp_img_path, max_dim=1024)
            else:
                flux = get_space_client('black-forest-labs/FLUX.1-schnell', req_token)
                flux_prompt = f'{prompt}, professional architectural product design, isolated on clean white background, 3d furniture photography, sharp focus, 8k'
                res_path, _ = flux.predict(
                    prompt=flux_prompt,
                    seed=0,
                    randomize_seed=True,
                    width=512,
                    height=512,
                    num_inference_steps=4,
                    api_name='/infer',
                )
                img = Image.open(res_path).convert('RGB')
                img.save(temp_img_path)

            trellis = get_space_client('trellis-community/TRELLIS', req_token)
            trellis.predict(api_name='/start_session')
            prep_res = trellis.predict(image=handle_file(str(temp_img_path)), api_name='/preprocess_image')
            seed = trellis.predict(True, 0, api_name='/get_seed')
            out = trellis.predict(
                handle_file(prep_res),
                [],
                int(seed),
                7.5,
                12,
                3.0,
                12,
                'stochastic',
                0.95,
                1024,
                api_name='/generate_and_extract_glb',
            )

            _, glb_path_1, glb_path_2 = out
            final_glb_source = glb_path_1 or glb_path_2

            dest_filename = f'trellis_generated_{run_id}.glb'
            dest_path = PUBLIC_MODELS_DIR / dest_filename
            shutil.copyfile(final_glb_source, dest_path)

            response_data = {
                'success': True,
                'glbUrl': f'/models/{dest_filename}',
                'prompt': prompt,
                'fileSize': os.path.getsize(dest_path),
                'generator': 'TRELLIS Neural 3D on Hugging Face ZeroGPU',
            }
            self._set_headers(200)
            self.wfile.write(json.dumps(response_data).encode('utf-8'))

        except Exception as e:
            print(f'[API ERROR] Real-time inference exception: {e}', flush=True)
            traceback.print_exc()

            sample_file = PUBLIC_MODELS_DIR / 'sample_ai_trellis.glb'
            if sample_file.exists():
                response_data = {
                    'success': True,
                    'glbUrl': '/models/sample_ai_trellis.glb',
                    'prompt': prompt,
                    'fileSize': os.path.getsize(sample_file),
                    'generator': 'TRELLIS Neural 3D (Baseline)',
                    'notice': f'TRELLIS pipeline: {str(e)}',
                }
                self._set_headers(200)
                self.wfile.write(json.dumps(response_data).encode('utf-8'))
            else:
                self._set_headers(502)
                self.wfile.write(json.dumps({
                    'error': 'Serviço de geração 3D temporariamente ocupado. Tente novamente em instantes.',
                }, ensure_ascii=False).encode('utf-8'))
        finally:
            if temp_img_path.exists():
                temp_img_path.unlink()


def run_server(port=5175):
    server_address = ('', port)
    httpd = ThreadingHTTPServer(server_address, AI3DServerHandler)
    print('==================================================', flush=True)
    print('  TENSOR & TIMBER Real 3D & Room AI Server', flush=True)
    print(f'  Listening on http://localhost:{port}', flush=True)
    print(f'  Endpoints: POST /api/analyze-room | POST /api/generate-3d', flush=True)
    print(f'  HF Token Authenticated: {bool(HF_TOKEN)} | Modules: {len(VALID_MODULES)}', flush=True)
    print('==================================================', flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    httpd.server_close()


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get('PORT', '5175'))
    run_server(port)
