# remote-lab

Windows PC의 화면과 마우스·키보드를 **에이전트가 쓰기 좋은 HTTP API**로 열어 주는 MVP입니다.
MCP 브리지를 함께 제공하므로 Claude Code 같은 에이전트에 바로 연결할 수 있습니다.

```
[에이전트] ── MCP(stdio) ── mcp_bridge.py ── HTTP ──> remote-lab 서버 (Windows 호스트)
                                                     ├ mss: 화면 캡처 + 축소 + 커서 표시
                                                     ├ SendInput: 마우스/키보드 (유니코드 입력)
                                                     ├ EnumWindows: 창 목록과 포커스
                                                     ├ UI Automation: 접근성 트리 (버튼·입력칸을 ref로 조작)
                                                     └ 공유 폴더: 파일 업로드/다운로드
```

## 실행 (호스트 PC)

```powershell
uv sync
uv run remote-lab                         # 127.0.0.1:8765, 토큰은 ~/.remote-lab/token에 자동 생성
uv run remote-lab --host 100.x.y.z        # 다른 PC에서 접속: Tailscale IP로 바인딩
```

실행하면 토큰과 사람용 실시간 뷰어 주소(`/view?token=...`)가 출력됩니다.

> 토큰을 가진 사람은 이 PC를 완전히 조작할 수 있습니다. 포트를 인터넷에 직접 열지 말고 Tailscale 같은 사설망 안에서만 쓰세요.

## 에이전트에 연결 (Claude Code)

```powershell
claude mcp add remote-lab -e REMOTE_LAB_URL=http://127.0.0.1:8765 -e REMOTE_LAB_TOKEN=<token> -- python C:\path\to\remote-lab\mcp_bridge.py
```

`mcp_bridge.py`는 표준 라이브러리만 씁니다. 그래서 에이전트가 도는 다른 PC나 Mac에도 이 파일 하나만 복사하면 됩니다.
같은 PC에서 쓸 때는 토큰을 생략해도 `~/.remote-lab/token`을 자동으로 읽습니다.

MCP 도구: `ui_tree`, `ui_action`, `list_files`, `upload_file`, `download_file`, `delete_file`, `wake_pc`, `screenshot`, `click`, `move_mouse`, `drag`, `scroll`, `type_text`, `press_key`, `list_windows`, `focus_window`, `wait`
- 모든 좌표는 **가장 최근 스크린샷의 픽셀 좌표**입니다. 에이전트가 축소 비율을 계산할 필요가 없습니다.
- 동작 도구에 `screenshot: true`를 주면 동작 후 화면을 바로 돌려받습니다.

## 접근성 트리 (권장 경로)

스크린샷에서 좌표를 짐작하는 대신, 창의 UI 요소를 이름·역할·상태와 함께 받아 **ref로 직접 조작**합니다.

```
[e1] Window "제목 없음 - 메모장"
  [e2] Document "텍스트 편집기" {value}
  [e5] TabItem "제목 없음. 수정되지 않았습니다." (selected) {select}
  [e8] Button "새 탭 추가" {invoke}
  [e9] MenuItem "파일" (collapsed) {invoke,expand}
```

- `invoke`, `set_value`, `toggle`, `expand`/`collapse`, `select`, `scroll_into_view`, `read_text`는 마우스와 키보드를 쓰지 않습니다.
  **창이 맨 앞에 있지 않아도** 동작하므로, 사람이 PC를 함께 쓰는 중에도 포커스를 두고 다투지 않습니다.
- `click`, `double_click`, `right_click`은 요소 중앙에 실제 마우스를 씁니다. 그 지점이 다른 앱의 창에 가려져 있으면 409로 거부합니다.
- `read_text`는 문서나 입력칸의 전체 텍스트를 읽습니다. 입력 결과를 확인할 때 스크린샷보다 정확합니다.
- ref는 `/tree`를 호출할 때마다 새로 매겨집니다. 오래된 ref를 쓰면 410이 돌아옵니다.

```bash
curl -H "Authorization: Bearer $T" "localhost:8765/tree?title=Notepad.exe"
curl -H "Authorization: Bearer $T" -X POST localhost:8765/element -d '{"ref":"e8","action":"invoke"}'
curl -H "Authorization: Bearer $T" -X POST localhost:8765/element -d '{"ref":"e2","action":"set_value","value":"안녕"}'
```

지원 범위: Win32, WinUI, WPF, UWP 앱(메모장, 탐색기, 설정, 오피스 등)과 Chrome의 브라우저 UI는 잘 보입니다.
반면 **Electron 앱**(VS Code, Slack, Orca 등)은 기본으로 접근성이 꺼져 있어 거의 보이지 않고, 게임이나 직접 그리는 UI도 보이지 않습니다.
이런 앱에는 스크린샷과 좌표 클릭을 쓰세요.

## 원격 전원 켜기 (Wake-on-LAN)

꺼진 PC는 인터넷에서 직접 닿을 수 없습니다. 그래서 **같은 LAN에 항상 켜져 있는 기기**(다른 PC, 라즈베리파이, NAS)가 매직 패킷을 대신 보내야 합니다.
`remote_lab/wol.py`와 `auth.py`는 표준 라이브러리만 쓰므로, 이 두 파일만 그 기기에 복사하면 됩니다.

**1. 깨울 PC에서: WOL 준비 상태 진단**

```powershell
uv run remote-lab-wol check
```

유선 랜카드, 매직 패킷 설정, "이 장치로 컴퓨터를 깨울 수 있음" 허용, 절전 기능, 빠른 시작, 노트북 여부를 확인해서 `OK/WARN/FAIL`로 알려 줍니다.
여기서 나온 MAC 주소를 다음 단계에 씁니다. BIOS 설정(Wake on LAN, ErP)은 Windows에서 읽을 수 없으니 직접 확인하세요.

**2. 항상 켜진 기기에서: 릴레이 실행과 대상 등록**

```bash
python wol.py serve --host <Tailscale IP> --port 8766        # 토큰이 출력됨
python wol.py add omen F8:ED:FC:69:DF:B8 --host 192.168.0.20  # host는 켜졌는지 확인할 때 씀
python wol.py send omen --wait                                # 켜서 remote-lab 포트(8765)가 응답할 때까지 대기
```

Windows 호스트 서버(`remote-lab`)에도 같은 `/wol` 경로가 있어서, 다른 PC를 깨우는 릴레이로 쓸 수도 있습니다.

**3. 에이전트에서**: MCP 도구 `wake_pc`를 씁니다. 릴레이 주소는 `REMOTE_LAB_WOL_URL`, 토큰은 `REMOTE_LAB_WOL_TOKEN`으로 지정합니다.
깨울 PC는 꺼져 있으므로, 이 주소는 `REMOTE_LAB_URL`과 다른 기기여야 합니다.

```powershell
claude mcp add remote-lab -e REMOTE_LAB_URL=http://<PC>:8765 -e REMOTE_LAB_TOKEN=<t1> -e REMOTE_LAB_WOL_URL=http://<relay>:8766 -e REMOTE_LAB_WOL_TOKEN=<t2> -- python mcp_bridge.py
```

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/wol` | `{"name": "omen"}` 또는 `{"mac": "..."}`. `"wait": true`면 켜질 때까지 대기(`timeout`, 최대 600초) |
| GET/POST | `/wol/targets` | 저장된 대상 조회 / `{"name","mac","host","broadcast","check_port"}` 저장 |
| GET | `/wol/check` | 이 PC가 WOL로 깨어날 준비가 됐는지 진단 (Windows) |

참고: 패킷은 모든 로컬 인터페이스로 `255.255.255.255`와 `x.y.z.255`에 함께 보냅니다. Tailscale 같은 오버레이 망(100.64.0.0/10)에는 브로드캐스트가 없으므로 건너뜁니다.

## 파일 전송

에이전트와 PC 사이에 파일을 주고받는 통로는 **공유 폴더 하나**입니다. 기본 위치는 `~/remote-lab-files`이고, `--files-root`로 바꿀 수 있습니다.

- 모든 경로는 공유 폴더 기준 상대 경로입니다(`docs/보고서.pdf`). `..`, 절대 경로, 드라이브 문자, UNC 경로, 폴더 밖을 가리키는 정션·심볼릭 링크, `NUL` 같은 장치 이름, `파일:스트림` 형식은 모두 거부합니다.
  토큰이 새어 나가도 이 폴더 밖의 파일은 읽거나 덮어쓸 수 없습니다.
- 응답에 Windows 절대 경로(`abs_path`)가 들어 있습니다. 에이전트는 이 경로를 앱의 열기/저장 대화상자에 입력해서 업로드한 파일을 바로 열 수 있습니다.
- 업로드는 임시 파일에 쓴 뒤 한 번에 바꿔 넣습니다. 그래서 중간에 끊겨도 반쯤 쓴 파일이 남지 않습니다. 같은 이름이 있으면 `overwrite`를 줘야 덮어씁니다.
- 삭제는 파일과 빈 폴더만 됩니다(폴더 통째 삭제는 없음). 최대 업로드 크기는 `--max-upload-mb`(기본 2048)입니다.
- 사람이 PC를 쓰는 중(`paused`)에도 파일 전송은 됩니다. 마우스·키보드를 건드리지 않기 때문입니다. **긴급 정지** 중에는 쓰기(업로드·이동·삭제)를 거부하고 읽기만 허용합니다.

MCP에서는 `upload_file`(에이전트 쪽 파일 `local_path` 또는 `text`를 PC로), `download_file`(PC의 파일을 `local_path`로 저장하거나, 생략하면 텍스트·이미지를 바로 보여 줌), `list_files`, `delete_file`을 씁니다.

```bash
curl -H "Authorization: Bearer $T" -T report.pdf "localhost:8765/files/upload?path=docs/report.pdf"
curl -H "Authorization: Bearer $T" -o out.pdf "localhost:8765/files/download?path=docs/report.pdf"
```

## 사람과 함께 쓰기: 작업 중 표시와 자동 정지

에이전트가 입력을 보내기 시작하면 모든 모니터 상단에 **"에이전트가 이 PC를 조작하는 중"** 배너가 뜹니다.

- **자동 정지**: 사람이 마우스를 움직이거나 클릭하거나 키를 누르면, 에이전트의 다음 동작은 `423`으로 거부됩니다(배너는 주황색 "일시정지"로 바뀜).
  긴 타이핑이나 드래그는 도중에도 멈춥니다. 사람 입력이 `--resume-after`초(기본 10초) 동안 없으면 자동으로 재개됩니다.
- **긴급 정지**: **Ctrl+Alt+F12**를 누르면 에이전트가 완전히 멈추고(배너는 빨간색), 다시 누르면 재개를 허용합니다.
  에이전트는 이 단축키를 보낼 수 없고, 다른 프로그램이 주입한 단축키로도 정지가 풀리지 않습니다.
  원격에서는 `/view` 페이지의 버튼이나 `POST /control {"action":"stop"|"resume"}`으로도 할 수 있습니다.
- 사람과 에이전트의 구분: Windows는 프로그램이 보낸 입력에 "주입됨" 표시를 붙입니다. 저수준 입력 후크가 이 표시를 보고 실제 장치에서 온 입력만 사람 입력으로 셉니다.
  손이 마우스에 닿아 생기는 몇 픽셀 떨림은 무시합니다. **무슨 키를 눌렀는지는 기록하지 않고 시각만 남깁니다.**
- 배너는 클릭이 통과하고 포커스를 가져가지 않으며, **화면 캡처에서 제외**됩니다(에이전트 스크린샷, 녹화 프로그램, 원격 데스크톱 화면에도 안 보임).
- 스크린샷, 접근성 트리 읽기, `read_text` 같은 읽기 작업은 정지 중에도 허용됩니다.
- 에이전트 동작이 `--idle-after`초(기본 20초) 동안 없으면 배너가 사라지고 후크도 해제됩니다.

옵션: `--no-overlay`(배너 끄기), `--no-yield`(자동 정지 끄기, 권장하지 않음), `--resume-after 10`, `--idle-after 20`

## HTTP API

인증은 `Authorization: Bearer <token>` 헤더나 `?token=` 쿼리로 합니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/health` | 생존 확인 (인증 불필요) |
| GET | `/info` | 모니터, 커서, 포그라운드 창, 마지막 스크린샷의 좌표 변환 정보 |
| GET | `/screenshot` | `monitor`(0=전체, 1=주 모니터), `hwnd`(창 영역), `x,y,w,h`(영역), `max_width`(기본 1280, 0=원본), `format`(jpeg/png), `quality`, `cursor`(0/1). 응답 헤더 `X-Transform`에 좌표 변환 정보 |
| GET | `/windows` | 보이는 최상위 창 목록 |
| POST | `/focus` | `{"hwnd": 123}` 또는 `{"title": "메모장"}` (제목 일부나 `notepad.exe`) |
| POST | `/action` | 동작 하나, 또는 `{"actions": [...], "space": "image"}` 배치 |
| GET | `/tree` | 접근성 트리. `hwnd` 또는 `title`(기본: 맨 앞 창), `query`(이름 검색), `all=1`(컨테이너 포함), `offscreen=1`, `max_nodes` |
| POST | `/element` | `{"ref","action","value"}`. action: `invoke` `click` `double_click` `right_click` `set_value` `toggle` `expand` `collapse` `select` `focus` `scroll_into_view` `read_text` `info` |
| GET | `/files` | 공유 폴더 목록(`path=하위/폴더`) 또는 파일 정보 |
| GET | `/files/download` | `path=` 파일 내용 그대로 |
| PUT | `/files/upload` | `path=`, `overwrite=1`. 본문이 곧 파일 내용 (`Content-Length` 필요) |
| POST | `/files/mkdir` · `/files/delete` · `/files/move` | `{"path"}` · `{"path"}` · `{"from","to","overwrite"}` |
| GET | `/control` | 에이전트 상태: `idle` `active` `paused`(사람 사용 중) `stopped`(긴급 정지) |
| POST | `/control` | `{"action": "stop" \| "resume"}`. 사람용이며, MCP 도구에는 노출하지 않습니다 |
| GET | `/view` | 사람이 에이전트 동작을 지켜보는 실시간 뷰어 (정지/재개 버튼 포함) |

동작 종류 (`space`: `"screen"`(기본, 물리 픽셀) 또는 `"image"`(마지막 스크린샷 기준)):

```json
{"type": "click", "x": 100, "y": 200, "button": "left", "count": 1}
{"type": "double_click", "x": 100, "y": 200}
{"type": "right_click", "x": 100, "y": 200}
{"type": "move", "x": 100, "y": 200}
{"type": "drag", "x": 10, "y": 10, "to_x": 300, "to_y": 300, "duration_ms": 300}
{"type": "scroll", "direction": "down", "amount": 3, "x": 500, "y": 400}
{"type": "key", "key": "ctrl+shift+t", "repeat": 1}
{"type": "type", "text": "안녕하세요\n"}
{"type": "mouse_down", "button": "left"}   {"type": "mouse_up"}
{"type": "wait", "ms": 500}
{"type": "focus", "hwnd": 123}            {"type": "focus", "title": "메모장"}
```

### 안전장치: `require_foreground`

배치나 개별 동작에 `"require_foreground": "<제목 일부 | 프로세스명 | hwnd>"`를 주면 됩니다. 서버는 **각 입력 직전에**
포그라운드 창을 확인하고, 다르면 입력을 보내지 않고 409로 중단합니다. 사람이 같은 PC를 함께 쓰는 중이면
포커스가 수시로 바뀌므로 꼭 쓰세요. `focus` 동작과 같은 배치에 넣으면 포커스 전환과 입력이 서버 안에서
연달아 실행돼 끼어들 틈이 거의 없습니다.

```json
{"require_foreground": "메모장", "actions": [
  {"type": "focus", "title": "메모장"},
  {"type": "type", "text": "안녕하세요"}]}
```

MCP 도구에서는 `type_text`, `press_key`, `click` 등에 `window` 파라미터로 같은 기능을 씁니다.

예시:

```bash
curl -H "Authorization: Bearer $T" "localhost:8765/screenshot" -o s.jpg
curl -H "Authorization: Bearer $T" -X POST localhost:8765/action \
  -d '{"space":"image","actions":[{"type":"click","x":640,"y":400},{"type":"type","text":"hello"},{"type":"key","key":"enter"}]}'
```

## 알려진 한계 (MVP)

- **관리자 권한 창**: 서버를 일반 권한으로 실행하면 관리자 권한으로 실행된 창에는 입력이 들어가지 않습니다(UIPI). 필요하면 서버도 관리자로 실행하세요.
- **잠금화면, UAC 확인 창, 로그인 화면**은 캡처도 조작도 되지 않습니다. 해결하려면 SYSTEM 권한 서비스가 필요합니다.
- 좌표 변환은 서버 전체에서 "마지막 스크린샷" 하나를 공유합니다. 에이전트 여러 개가 동시에 쓰면 서로 간섭합니다.
- 캡처는 GDI 기반(mss)이라 장당 약 0.2초 걸립니다. 에이전트 용도로는 충분하지만 실시간 영상 스트리밍용은 아닙니다.
- 창 제목은 앱이 바꿀 수 있습니다. 예를 들어 Windows 11 메모장은 새 탭 제목을 첫 줄 내용으로 바꿉니다. 그래서 제목 가드가 도중에 막힐 수 있으니, 안정적인 프로세스명(`Notepad.exe`)이나 hwnd로 가드하는 편이 낫습니다. 다만 프로세스명 가드는 같은 창 안의 탭은 구분하지 못합니다.
- `hwnd` 스크린샷은 그 창이 화면에 보이는 부분만 찍습니다. 다른 창에 가려져 있으면 가린 창이 찍힙니다.
- 일부 컨트롤은 마우스를 올렸을 때만 트리에 나타납니다(예: 메모장 탭의 닫기 버튼). 이럴 때는 단축키나 좌표 클릭을 쓰세요.
- 응답하지 않는 앱에 UIA를 호출하면 최대 30초(트리는 60초) 뒤 504로 끝납니다. 그동안 UIA 작업용 스레드가 막혀 있어, 다른 UIA 요청도 함께 기다립니다.
- 일부 게임이나 보안 프로그램은 SendInput으로 주입한 입력을 무시합니다.
