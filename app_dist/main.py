"""
Roundtable v4.0.0 - 메인 GUI  (구 회의녹음요약)
탭 구성: 녹음/변환 | 회의목록 | 예비검토보고서 | 설정

※ 개명은 표시명·exe명에만 적용한다. 저장 경로(APP_DATA_DIR·recording_dir)와
  Drive 폴더명·설정 키는 그대로 두어야 기존 녹음·회의록·연동이 끊기지 않는다.
자동화 파이프라인: STT → (화자이름) → 요약 → 로컬 저장 → Drive 업로드(선택)
Google Drive A방식: 각 사용자가 직접 OAuth 자격증명 설정

v3 신규 기능:
  F-01: 회의목록 탭 — 요약/STT 분리뷰 + 5개 액션 버튼
  F-02: PDF 내보내기 / Markdown→HTML 렌더링 인쇄 고도화
  F-03: 전 방식 MD 파일 저장 통일
  F-04: 흐름 중심 요약 방식 추가
  F-05: 설정 탭 — ChatGPT API 섹션 추가
  F-06: 녹음탭 — 흐름중심 옵션 + ChatGPT 엔진 선택
  F-06-S: 저장 구조 3폴더 분리 (MP3 / STT .md / 회의록 .md)
"""
import sys
import os
import re
import webbrowser
import threading
import queue
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext, simpledialog
from datetime import datetime
from pathlib import Path

# 앱 폴더를 모듈 경로에 추가
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config
import database
import recorder as rec_mod
import gemini_service as gemini
import claude_service as claude
import clova_service as clova
import file_manager as fm
import google_drive as gdrive
import prescreen_tab
import audio_player
import updater

# ── 색상 / 스타일 상수 ──────────────────────────────────
APP_VERSION = "4.2.3"
APP_NAME    = "Roundtable"

BG          = "#F5F6FA"
SIDEBAR_BG  = "#2C3E50"
ACCENT      = "#3498DB"
ACCENT_DARK = "#2980B9"
SUCCESS     = "#27AE60"
DANGER      = "#E74C3C"
WARNING     = "#F39C12"
TEXT        = "#2C3E50"
TEXT_LIGHT  = "#7F8C8D"
WHITE       = "#FFFFFF"
CARD_BG     = "#FFFFFF"
BORDER      = "#E0E0E0"

FONT_TITLE  = ("맑은 고딕", 16, "bold")
FONT_H2     = ("맑은 고딕", 12, "bold")
FONT_BODY   = ("맑은 고딕", 10)
FONT_SMALL  = ("맑은 고딕", 9)
FONT_BTN    = ("맑은 고딕", 10, "bold")


# ════════════════════════════════════════════════════════
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Roundtable v{APP_VERSION}")
        self.geometry("960x760")
        self.minsize(800, 600)
        self.configure(bg=BG)
        self.resizable(True, True)

        # 앱 아이콘 설정
        try:
            _base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
            _ico = os.path.join(_base, 'app_icon.ico')
            if os.path.exists(_ico):
                self.wm_iconbitmap(_ico)
        except Exception:
            pass

        # 앱 데이터 초기화
        config.ensure_dirs()
        database.init_database()
        self._cfg = config.load_config()

        # 절전 방지 초기화 (Windows 전용)
        self._sleep_prevention_active = False
        try:
            import ctypes
            self._kernel32 = ctypes.windll.kernel32
            self._ES_CONTINUOUS      = 0x80000000
            self._ES_SYSTEM_REQUIRED = 0x00000001
        except Exception:
            self._kernel32 = None

        # 상태 변수
        self._recorder      = rec_mod.AudioRecorder()
        self._cancel_event  = threading.Event()
        self._current_mp3   = None
        self._stt_text      = ""
        self._summary_text  = ""
        self._meeting_id    = None
        self._processing    = False

        # 파이프라인 임시 저장
        # 본당·단체회의 양식은 config.json 에 parish_enabled 가 켜진 PC에서만 노출(직원 배포본은 꺼짐)
        self._parish = bool(self._cfg.get("parish_enabled", False))
        if not self._parish and self._cfg.get("summary_mode") == "org":
            self._cfg["summary_mode"] = "topic"
        self._pipeline_sum_mode    = self._cfg.get("summary_mode", "topic")
        self._pipeline_ai_engine   = self._cfg.get("summary_engine", "gemini")  # "gemini" | "claude" | "chatgpt"
        self._pipeline_company_name = ""  # IR 미팅 모드 전용: 혁신의숲 API 조회 기업명
        self._pipeline_stt_engine  = self._cfg.get("stt_engine", "gemini")      # "gemini" | "clova"
        self._pipeline_stt_engine_used = ""   # ★ v3.1.4: 실제 STT 엔진(폴백 반영, 회의록 표기용)
        self._pipeline_rename_spk  = False
        self._current_sum_path     = None
        self._metrics_text         = ""
        self._selected_meeting_data = {}

        self._build_ui()
        self._apply_style()
        self._refresh_list()
        self._tick()

        # 앱 종료 시 절전 방지 반드시 해제
        self.protocol("WM_DELETE_WINDOW", self._on_app_close)

        # 첫 실행 마법사 (API 키 없을 때)
        if not self._cfg.get("gemini_api_key", "").strip():
            self.after(200, self._show_first_run_wizard)

        # 자동 업데이트 점검 (설치형일 때만, UI 뜬 뒤 3초)
        self._upd_busy = False
        self.after(3000, self._start_update_check)

    # ── 자동 업데이트 ────────────────────────────────────
    def _is_busy_for_update(self) -> bool:
        recording = getattr(self._recorder, "_stream", None) is not None
        return recording or self._processing

    def _start_update_check(self, manual=False):
        if not manual and not updater.is_frozen():
            return
        if self._upd_busy:
            return
        self._upd_busy = True
        q = queue.Queue()

        def work():
            try:
                q.put(("ok", updater.check(APP_VERSION)))
            except Exception as e:
                q.put(("err", str(e)))
        threading.Thread(target=work, daemon=True).start()
        self._poll_update_check(q, manual)

    def _poll_update_check(self, q, manual):
        try:
            kind, val = q.get_nowait()
        except queue.Empty:
            self.after(200, lambda: self._poll_update_check(q, manual))
            return
        self._upd_busy = False
        if kind == "err":
            updater.log(f"점검 실패: {val}")
            if manual:
                messagebox.showerror("업데이트 확인 실패", val)
            return
        if val is None:
            updater.log(f"최신 버전 사용 중 (v{APP_VERSION})")
            if manual:
                messagebox.showinfo("업데이트", f"최신 버전입니다. (v{APP_VERSION})")
            return
        self._offer_update(val, manual)

    def _offer_update(self, info, manual=False):
        if self._is_busy_for_update():
            if manual:
                messagebox.showinfo("업데이트", "녹음 또는 처리 중입니다. 끝난 뒤 다시 시도해 주세요.")
            else:   # 작업 중에는 방해하지 않고 10분 뒤 다시 확인
                self.after(600000, self._start_update_check)
            return
        notes = info.get("notes", "").strip()
        msg = f"새 버전 v{info['version']} 이(가) 있습니다. (현재 v{APP_VERSION})\n"
        if notes:
            msg += f"\n{notes}\n"
        msg += "\n지금 업데이트할까요? 설치 후 앱이 자동으로 다시 실행됩니다."
        if not messagebox.askyesno("업데이트", msg):
            return
        if not updater.is_frozen():
            messagebox.showinfo("업데이트", "개발(소스) 실행 중에는 설치하지 않습니다.")
            return
        self._download_and_install(info)

    def _download_and_install(self, info):
        dlg = tk.Toplevel(self)
        dlg.title("업데이트 다운로드")
        dlg.geometry("360x110")
        dlg.transient(self)
        dlg.protocol("WM_DELETE_WINDOW", lambda: None)
        lbl = tk.Label(dlg, text=f"v{info['version']} 다운로드 중...", font=FONT_BODY)
        lbl.pack(pady=(16, 6))
        bar = ttk.Progressbar(dlg, length=300, maximum=100)
        bar.pack()
        q = queue.Queue()

        def work():
            try:
                path = updater.download_installer(
                    info, progress_cb=lambda v: q.put(("p", v)))
                q.put(("done", path))
            except Exception as e:
                q.put(("err", str(e)))
        threading.Thread(target=work, daemon=True).start()

        def poll():
            last = None
            try:
                while True:
                    last = q.get_nowait()
                    if last[0] != "p":
                        break
                    bar["value"] = last[1] * 100
            except queue.Empty:
                pass
            if last is None or last[0] == "p":
                self.after(200, poll)
                return
            if last[0] == "err":
                dlg.destroy()
                updater.log(f"설치 실패: {last[1]}")
                messagebox.showerror("업데이트 실패", last[1])
                return
            lbl.config(text="설치 프로그램을 실행합니다. 잠시 후 앱이 다시 열립니다.")
            dlg.update()
            updater.log(f"v{info['version']} 설치 시작")
            updater.launch_installer(last[1])
            self._on_app_close()
            os._exit(0)
        poll()

    def _on_app_close(self):
        """앱 종료 핸들러 — 절전 방지 및 오디오 재생 반드시 해제 후 종료"""
        self._set_sleep_prevention(False)
        for attr in ("_rec_player", "_list_player"):
            player = getattr(self, attr, None)
            if player is not None:
                player.shutdown()
        self.destroy()

    # ── UI 구성 ──────────────────────────────────────────
    def _build_ui(self):
        # 헤더
        hdr = tk.Frame(self, bg=SIDEBAR_BG, height=56)
        hdr.pack(fill="x")
        hdr.pack_propagate(False)
        tk.Label(hdr, text=f"🎙 {APP_NAME}",
                 font=FONT_TITLE, bg=SIDEBAR_BG, fg=WHITE).pack(side="left", padx=20, pady=10)
        tk.Label(hdr, text="회의 녹음·요약  ·  예비검토보고서",
                 font=FONT_SMALL, bg=SIDEBAR_BG, fg="#AEB6BF").pack(side="left", pady=14)

        # 탭
        self._nb = ttk.Notebook(self)
        self._nb.pack(fill="both", expand=True)

        self._tab_rec  = tk.Frame(self._nb, bg=BG)
        self._tab_list = tk.Frame(self._nb, bg=BG)
        self._tab_cfg  = tk.Frame(self._nb, bg=BG)

        self._nb.add(self._tab_rec,  text="  🎙 녹음/변환  ")
        self._nb.add(self._tab_list, text="  📋 회의목록  ")

        # 예비검토보고서 탭은 엔진이 실제로 있을 때만 노출한다.
        # (엔진 없는 배포본에서 잠긴 탭이 보이면 정체불명의 기능으로 읽힌다.
        #  설정 탭의 엔진 경로 카드는 항상 있으므로 지정 후 재시작하면 나타난다)
        self._prescreen = None
        if prescreen_tab.engine_available(self._cfg):
            self._tab_pre = tk.Frame(self._nb, bg=BG)
            self._nb.add(self._tab_pre, text="  📑 예비검토보고서  ")

        self._nb.add(self._tab_cfg,  text="  ⚙ 설정  ")

        self._build_tab_record()
        self._build_tab_list()
        if prescreen_tab.engine_available(self._cfg):
            self._prescreen = prescreen_tab.PrescreenTab(self._tab_pre, self)
        self._build_tab_settings()

    def _apply_style(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab",
                        font=("맑은 고딕", 9),
                        padding=[10, 6],
                        background="#DDE3EA",
                        foreground=TEXT)
        style.map("TNotebook.Tab",
                  background=[("selected", ACCENT)],
                  foreground=[("selected", WHITE)],
                  font=[("selected", ("맑은 고딕", 12, "bold"))],
                  padding=[("selected", [16, 10])])
        style.configure("TProgressbar", troughcolor=BORDER,
                        background=ACCENT, thickness=12)

        # 회의목록 내 분리뷰 탭 — 선택 시 다른 탭보다 크게 강조
        style.configure("Detail.TNotebook", background=CARD_BG, borderwidth=0)
        style.configure("Detail.TNotebook.Tab",
                        font=("맑은 고딕", 10),
                        padding=[14, 7],
                        background="#DDE3EA",
                        foreground=TEXT)
        style.map("Detail.TNotebook.Tab",
                  background=[("selected", ACCENT)],
                  foreground=[("selected", WHITE)],
                  font=[("selected", ("맑은 고딕", 11, "bold"))],
                  padding=[("selected", [22, 11])])

    # ════════════════════════════════════════════════════
    # 탭 1 : 녹음/변환
    # ════════════════════════════════════════════════════
    def _build_tab_record(self):
        parent = self._tab_rec

        # ── 하단 고정: 저장 상태 (항상 보임) ──
        save_footer = tk.Frame(parent, bg=CARD_BG,
                               highlightthickness=1, highlightbackground=BORDER)
        save_footer.pack(side="bottom", fill="x", padx=20, pady=(4, 8))
        save_inner = tk.Frame(save_footer, bg=CARD_BG)
        save_inner.pack(fill="x", padx=12, pady=6)
        tk.Label(save_inner, text="💾 저장 & 업로드 상태",
                 font=FONT_H2, bg=CARD_BG, fg=TEXT).pack(anchor="w")
        ttk.Separator(save_inner).pack(fill="x", pady=(4, 6))
        self._save_status_var = tk.StringVar(value="파이프라인을 실행하면 자동으로 저장됩니다.")
        tk.Label(save_inner, textvariable=self._save_status_var,
                 font=FONT_BODY, bg=CARD_BG, fg=TEXT_LIGHT,
                 wraplength=860, justify="left").pack(anchor="w")

        # ── Canvas + Scrollbar (녹음/STT/요약 섹션) ──
        canvas = tk.Canvas(parent, bg=BG, highlightthickness=0)
        sb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(fill="both", expand=True)

        inner = tk.Frame(canvas, bg=BG)
        cwin  = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _resize(e):
            canvas.itemconfig(cwin, width=e.width)
        canvas.bind("<Configure>", _resize)
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        # 마우스 휠 스크롤 (탭 1)
        def _on_rec_scroll(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _on_rec_scroll))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

        pad = {"padx": 20, "pady": 5}

        # ─ 섹션 1: 녹음 ─────────────────────────────────
        self._card(inner, "🎙 녹음").pack(fill="x", **pad)
        rec_card = self._last_card

        # 마이크 선택
        mic_row = tk.Frame(rec_card, bg=CARD_BG)
        mic_row.pack(fill="x", pady=(0, 8))
        tk.Label(mic_row, text="마이크:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(side="left")
        self._mic_var = tk.StringVar(value="기본 마이크")
        self._mic_cb  = ttk.Combobox(mic_row, textvariable=self._mic_var,
                                     width=36, state="readonly", font=FONT_BODY)
        self._mic_cb.pack(side="left", padx=8)
        self._refresh_mic_list()
        ttk.Button(mic_row, text="↻", width=3,
                   command=self._refresh_mic_list).pack(side="left")

        # 녹음 시간
        self._elapsed_var = tk.StringVar(value="00:00:00")
        tk.Label(rec_card, textvariable=self._elapsed_var,
                 font=("맑은 고딕", 20, "bold"),
                 bg=CARD_BG, fg=ACCENT).pack(pady=2)

        # 음량 바
        self._level_bar = ttk.Progressbar(rec_card, maximum=100, length=400)
        self._level_bar.pack(pady=2)

        # 녹음 버튼 행
        btn_row = tk.Frame(rec_card, bg=CARD_BG)
        btn_row.pack(pady=4)
        self._btn_rec   = self._btn(btn_row, "● 녹음 시작", ACCENT, self._toggle_record, w=14)
        self._btn_pause = self._btn(btn_row, "⏸ 일시정지", WARNING, self._toggle_pause, w=12)
        self._btn_stop  = self._btn(btn_row, "■ 중지", DANGER, self._stop_record, w=10)
        self._btn_rec.pack(side="left", padx=4)
        self._btn_pause.pack(side="left", padx=4)
        self._btn_stop.pack(side="left", padx=4)
        self._btn_pause.config(state="disabled")
        self._btn_stop.config(state="disabled")

        # 현재 파일 표시
        file_row = tk.Frame(rec_card, bg=CARD_BG)
        file_row.pack(fill="x", pady=(4, 0))
        tk.Label(file_row, text="선택 파일:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(side="left")
        self._cur_file_var = tk.StringVar(value="(없음)")
        tk.Label(file_row, textvariable=self._cur_file_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT,
                 wraplength=500, justify="left").pack(side="left", padx=8)
        self._btn(file_row, "📂 파일 선택", TEXT_LIGHT,
                  self._pick_audio_file, w=12).pack(side="right")
        # v4.0.1 — 요약 방식 선택을 설정 탭에서 여기(파일 선택 옆)로 이동
        self._btn_sum_mode = self._btn(
            file_row, self._sum_mode_button_label(), ACCENT,
            self._pick_pipeline_sum_mode_a, w=16)
        self._btn_sum_mode.pack(side="right", padx=(0, 6))

        # 선택된 녹음파일 바로 청취 (v4.0.5)
        self._rec_player = audio_player.AudioPlayerWidget(
            tk, ttk, rec_card, bg=CARD_BG, accent=ACCENT,
            text_light=TEXT_LIGHT, font_small=FONT_SMALL,
            on_share=self._share_audio_file)
        self._rec_player.pack(fill="x", pady=(6, 0))

        self._build_meta_card(inner, pad)

        # ─ 섹션 2: STT 변환 결과 ────────────────────────
        self._card(inner, "📝 STT 변환 결과").pack(fill="x", **pad)
        stt_card = self._last_card

        # 화자 수 선택 (1~8명 + 자동)
        spk_row = tk.Frame(stt_card, bg=CARD_BG)
        spk_row.pack(fill="x", pady=(0, 2))
        tk.Label(spk_row, text="화자 수:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(side="left")
        self._spk_var = tk.IntVar(value=0)
        for v, t in [(1,"1명"), (2,"2명"), (3,"3명"), (4,"4명"),
                     (5,"5명"), (6,"6명"), (7,"7명"), (8,"8명"), (0,"자동")]:
            tk.Radiobutton(spk_row, text=t, variable=self._spk_var, value=v,
                           bg=CARD_BG, fg=TEXT, font=FONT_BODY,
                           activebackground=CARD_BG).pack(side="left", padx=4)

        # STT 진행 바
        self._stt_prog = ttk.Progressbar(stt_card, maximum=100, length=500)
        self._stt_prog.pack(pady=2)
        self._stt_status_var = tk.StringVar(value="")
        tk.Label(stt_card, textvariable=self._stt_status_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack()

        # [▶ 변환 시작] + [📎 TXT 첨부] + [■ 중단]
        stt_btn_row = tk.Frame(stt_card, bg=CARD_BG)
        stt_btn_row.pack(pady=4)
        self._btn_pipeline = self._btn(stt_btn_row, "▶ 변환 시작",
                                       ACCENT, self._start_pipeline, w=18)
        self._btn_pipeline.pack(side="left", padx=4)
        self._btn_txt_import = self._btn(stt_btn_row, "📎 TXT 파일 첨부",
                                         "#8E44AD", self._import_txt_and_summarize, w=18)
        self._btn_txt_import.pack(side="left", padx=4)
        self._btn_cancel = self._btn(stt_btn_row, "■ 중단",
                                     DANGER, self._cancel_process, w=8)
        self._btn_cancel.pack(side="left", padx=4)
        self._btn_cancel.config(state="disabled")

        # STT 결과 표시
        tk.Label(stt_card, text="변환 결과:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, anchor="w").pack(fill="x", pady=(8, 2))
        self._stt_box = scrolledtext.ScrolledText(
            stt_card, height=5, font=FONT_BODY, wrap="word",
            bg="#FAFAFA", relief="solid", bd=1)
        self._stt_box.pack(fill="x")

        # 이전 회의록 참조 링크 (비교 분석용)
        obs_header = tk.Frame(stt_card, bg=CARD_BG)
        obs_header.pack(fill="x", pady=(10, 2))
        tk.Label(obs_header, text="📎 이전 회의록 참조 (Obsidian 링크, 비교 분석용)",
                 font=FONT_BODY, bg=CARD_BG, fg=TEXT).pack(side="left")
        self._btn_obs_add = self._btn(obs_header, "+ 추가", "#2980B9",
                                      self._obs_link_add, w=6)
        self._btn_obs_add.pack(side="right", padx=2)

        # 링크 목록 프레임 (스크롤 가능)
        self._obs_links_frame = tk.Frame(stt_card, bg=CARD_BG)
        self._obs_links_frame.pack(fill="x")
        self._obs_link_vars = []   # list of StringVar
        self._obs_link_rows = []   # list of Frame (for removal)
        # 초기 1개 행 추가
        self._obs_link_add()

        self._build_custom_prompt_card(inner, pad)

        # ─ 섹션 3: 회의록 요약 결과 ─────────────────────
        self._card(inner, "📋 회의록 요약 결과").pack(fill="x", **pad)
        sum_card = self._last_card

        # 요약 진행 바
        self._sum_prog = ttk.Progressbar(sum_card, maximum=100, length=500)
        self._sum_prog.pack(pady=2)
        self._sum_status_var = tk.StringVar(value="")
        tk.Label(sum_card, textvariable=self._sum_status_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack()

        # 요약 결과 표시
        tk.Label(sum_card, text="요약 결과:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, anchor="w").pack(fill="x", pady=(4, 2))
        self._sum_box = scrolledtext.ScrolledText(
            sum_card, height=8, font=FONT_BODY, wrap="word",
            bg="#FAFAFA", relief="solid", bd=1)
        self._sum_box.pack(fill="x")

        # 커스텀 재요약 버튼
        resummarize_row = tk.Frame(sum_card, bg=CARD_BG)
        resummarize_row.pack(fill="x", pady=(6, 0))
        self._btn_resummarize = self._btn(
            resummarize_row, "🔄 커스텀 재요약", SUCCESS, self._resummarize, w=16)
        self._btn_resummarize.pack(side="left", padx=4)
        self._btn_resummarize.config(state="disabled")
        tk.Label(resummarize_row,
                 text="← 위의 커스텀 프롬프트를 적용해 재요약",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(side="left")


        # ════ 영역 B: 회의록 추가 변환 (STT 파일 → 회의록) ════
        ttk.Separator(inner).pack(fill="x", padx=20, pady=10)
        self._fold_card(inner, "📝 회의록 추가 변환 (STT 파일 선택 → 회의록 생성)").pack(fill="x", padx=20, pady=5)
        b_card = self._last_card

        tk.Label(b_card,
                 text="저장된 STT 파일(.txt/.md)을 불러와 새로운 요약 방식으로 추가 변환합니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(0, 6))

        # STT 파일 선택 행
        b_file_row = tk.Frame(b_card, bg=CARD_BG)
        b_file_row.pack(fill="x", pady=4)
        tk.Label(b_file_row, text="STT 파일:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, width=10, anchor="w").pack(side="left")
        self._b_stt_file_var = tk.StringVar(value="(파일 미선택)")
        self._b_stt_path = None
        tk.Label(b_file_row, textvariable=self._b_stt_file_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(side="left", padx=4)
        self._btn(b_file_row, "📂 STT 파일 선택", ACCENT,
                  self._b_pick_stt_file, w=14).pack(side="right")

        # 커스텀 프롬프트 (1회성)
        cp_row = tk.Frame(b_card, bg=CARD_BG)
        cp_row.pack(fill="x", pady=4)
        tk.Label(cp_row, text="추가 요청:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, width=10, anchor="w").pack(side="left")
        self._b_custom_prompt = tk.Text(cp_row, font=FONT_BODY, width=50, height=3,
                                        wrap="word", relief="solid", bd=1)
        self._b_custom_prompt.pack(side="left", padx=4)
        tk.Label(cp_row,
                 text="(이번 변환에만 적용, 저장 안됨)",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(side="left")

        # 진행률
        self._b_status_var = tk.StringVar(value="")
        tk.Label(b_card, textvariable=self._b_status_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")

        # 버튼 행
        b_btn_row = tk.Frame(b_card, bg=CARD_BG)
        b_btn_row.pack(pady=6)
        self._btn_b_convert = self._btn(b_btn_row, "📝 회의록 변환", ACCENT,
                                        self._b_convert_meeting, w=14)
        self._btn_b_convert.pack(side="left", padx=4)
        self._btn_b_stop = self._btn(b_btn_row, "■ 중지", DANGER,
                                     self._b_stop_convert, w=8)
        self._btn_b_stop.pack(side="left", padx=4)
        self._btn_b_stop.config(state="disabled")

        # 요약 결과 표시
        self._b_result_box = tk.Text(
            b_card, height=8, font=FONT_BODY, wrap="word",
            bg="#FAFAFA", relief="solid", bd=1, state="disabled")
        self._b_result_box.pack(fill="x", pady=6)

    def _build_meta_card(self, inner, pad):
        """STT 변환 위 — 대화 중심 인물 · 참석자 · 파일 제목 · 저장 형식"""
        self._card(inner, "🙋 요약설정").pack(fill="x", **pad)
        card = self._last_card

        row = tk.Frame(card, bg=CARD_BG)
        row.pack(fill="x", pady=2)
        self._fp_enabled_var = tk.BooleanVar(value=self._cfg.get("focus_person_enabled", True))
        tk.Checkbutton(row, text="대화 중심 인물:", variable=self._fp_enabled_var,
                       bg=CARD_BG, font=FONT_BODY, activebackground=CARD_BG,
                       command=self._save_focus_person).pack(side="left")
        self._fp_name_var = tk.StringVar(
            value=(self._cfg.get("focus_person", "") or "").strip() or gemini.default_focus(self._cfg))
        # 입력하는 즉시 저장 — 다음 요약부터 적용
        self._fp_name_var.trace_add("write", lambda *_: self._save_focus_person())
        tk.Entry(row, textvariable=self._fp_name_var, font=FONT_BODY, width=18,
                 relief="solid", bd=1).pack(side="left", padx=(2, 14))
        tk.Label(row, text="참석자:", font=FONT_BODY, bg=CARD_BG, fg=TEXT).pack(side="left")
        self._attendees_var = tk.StringVar()
        # 직접 고친 참석자는 새 파일을 골라도 지우지 않는다
        self._attendees_var.trace_add("write", lambda *_: setattr(self, "_meta_used", False))
        tk.Entry(row, textvariable=self._attendees_var, font=FONT_BODY,
                 relief="solid", bd=1).pack(side="left", fill="x", expand=True, padx=4)
        focus_hint = (f"중심 인물을 비워 두면 {gemini.default_focus(self._cfg)} 기준입니다. "
                      if gemini.default_focus(self._cfg) else "중심 인물을 비워 두면 특정 인물 없이 요약합니다. ")
        tk.Label(card, text=focus_hint +
                            "참석자를 비워 두면 AI가 자동으로 판단합니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")

        row = tk.Frame(card, bg=CARD_BG)
        row.pack(fill="x", pady=(8, 2))
        tk.Label(row, text="파일 제목:", font=FONT_BODY, bg=CARD_BG, fg=TEXT).pack(side="left")
        self._title_auto = ""
        self._title_var = tk.StringVar()
        tk.Entry(row, textvariable=self._title_var, font=FONT_BODY,
                 relief="solid", bd=1).pack(side="left", fill="x", expand=True, padx=4)
        self._reset_title()
        tk.Label(card, text="묻지 않고 자동 저장합니다. 제목을 바꾸면 그 이름으로, "
                            "그대로 두면 요약에서 뽑은 제목으로 저장합니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")

        row = tk.Frame(card, bg=CARD_BG)
        row.pack(fill="x", pady=(8, 0))
        tk.Label(row, text="저장 형식:", font=FONT_BODY, bg=CARD_BG, fg=TEXT).pack(side="left")
        self._ext_vars = {}
        for label, key, default in (("STT 변환본", "stt_ext", "txt"),
                                    ("회의록(요약)", "summary_ext", "md")):
            tk.Label(row, text=label, font=FONT_BODY, bg=CARD_BG,
                     fg=TEXT_LIGHT).pack(side="left", padx=(12, 2))
            var = tk.StringVar(value=self._cfg.get(key, default))
            self._ext_vars[key] = var
            for ext, name in (("txt", "텍스트(.txt)"), ("md", "MD(.md)")):
                tk.Radiobutton(row, text=name, variable=var, value=ext, bg=CARD_BG,
                               font=FONT_BODY, activebackground=CARD_BG,
                               command=self._save_file_ext).pack(side="left", padx=2)
        tk.Label(card, text="Obsidian 노트는 항상 .md 로 저장합니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")

    def _build_custom_prompt_card(self, inner, pad):
        """STT 변환 아래 — 요약 커스텀 프롬프트 (입력 즉시 저장)"""
        self._card(inner, "🎯 요약 커스텀 프롬프트").pack(fill="x", **pad)
        outer = self._last_card
        # 펼침/접음 — 기본은 접음. 제목을 누르면 바뀐다.
        header, separator = outer.winfo_children()
        cp_card = tk.Frame(outer, bg=CARD_BG)
        separator.pack_forget()
        header.pack_configure(pady=0)
        header.config(cursor="hand2")
        self._cp_open = False

        def _title():
            state = "  (사용 중)" if self._cp_enabled_var.get() else ""
            header.config(text=f"{'▼' if self._cp_open else '▶'} 🎯 요약 커스텀 프롬프트{state}")

        def _toggle(_event=None):
            self._cp_open = not self._cp_open
            if self._cp_open:
                separator.pack(fill="x", pady=8)
                cp_card.pack(fill="x")
            else:
                separator.pack_forget()
                cp_card.pack_forget()
            _title()
        header.bind("<Button-1>", _toggle)

        self._cp_enabled_var = tk.BooleanVar(value=self._cfg.get("custom_prompt_enabled", False))
        self._cp_enabled_var.trace_add("write", lambda *_: _title())
        _title()
        tk.Checkbutton(cp_card, text="✅ 활성화 — 아래 지시사항을 요약 프롬프트에 추가합니다",
                       variable=self._cp_enabled_var, bg=CARD_BG, font=FONT_BODY,
                       activebackground=CARD_BG,
                       command=self._sync_custom_prompt).pack(anchor="w", pady=(0, 4))

        self._cp_text = scrolledtext.ScrolledText(
            cp_card, height=3, font=FONT_BODY, wrap="word",
            bg="#FAFAFA", relief="solid", bd=1)
        self._cp_text.insert("1.0", self._cfg.get("custom_prompt_text", ""))
        self._cp_text.pack(fill="x", pady=4)
        self._cp_text.edit_modified(False)

        def _on_modified(_event):
            if self._cp_text.edit_modified():
                self._sync_custom_prompt()
                self._cp_text.edit_modified(False)
        self._cp_text.bind("<<Modified>>", _on_modified)

        row = tk.Frame(cp_card, bg=CARD_BG)
        row.pack(fill="x")
        tk.Label(row, text="템플릿:", font=FONT_SMALL, bg=CARD_BG, fg=TEXT).pack(side="left")
        self._cp_tmpl_var = tk.StringVar()
        self._cp_tmpl_cb = ttk.Combobox(row, textvariable=self._cp_tmpl_var,
                                        width=20, state="readonly", font=FONT_SMALL)
        self._refresh_prompt_templates()
        self._cp_tmpl_cb.pack(side="left", padx=4)
        self._btn(row, "불러오기", TEXT_LIGHT, self._load_prompt_template, w=8).pack(side="left", padx=2)
        self._btn(row, "템플릿 저장", SUCCESS, self._save_prompt_template, w=10).pack(side="left", padx=2)
        self._btn(row, "삭제", DANGER, self._delete_prompt_template, w=6).pack(side="left", padx=2)
        self._btn(row, "초기화", TEXT_LIGHT, self._reset_custom_prompt, w=8).pack(side="left", padx=2)

        tk.Label(cp_card,
                 text='예: "기술 결정과 배포 일정을 강조해줘" | "결정사항을 목록으로 명확히 정리해줘"',
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(4, 0))

    def _reset_title(self):
        """파일 제목을 기본값(YYYYMMDD_모드)으로 되돌린다."""
        self._title_auto = self._make_default_name("")
        self._title_var.set(self._title_auto)

    def _refresh_title_default(self):
        """사용자가 고치지 않은 제목만 새 요약 방식·날짜에 맞춰 갱신"""
        if self._title_var.get().strip() in ("", self._title_auto):
            self._reset_title()

    def _custom_title(self) -> str:
        """사용자가 미리 입력한 제목 (기본값 그대로면 빈 문자열)"""
        typed = self._title_var.get().strip()
        if not typed or typed == self._title_auto:
            return ""
        return re.sub(r'[\\/:*?"<>|]', "_", typed)

    def _unique_name(self, name: str) -> str:
        """묻지 않고 저장하므로, 같은 이름의 저장본이 있으면 _2, _3 … 을 붙인다."""
        dirs = [Path(config.STT_SAVE_DIR), Path(config.SUMMARY_SAVE_DIR)]
        obs = (self._cfg.get("obsidian_meeting_dir") or "").strip()
        if obs:
            dirs.append(Path(obs))
        cand, n = name, 1
        while any((d / f"{cand}{suffix}.{ext}").exists()
                  for d in dirs
                  for suffix in ("", "_STT", "_회의록", "_재요약", "_커스텀요약")
                  for ext in ("txt", "md")):
            n += 1
            cand = f"{name}_{n}"
        return cand

    def _new_source_selected(self):
        """새 녹음·새 파일 — 이미 저장을 마친 회의의 참석자는 비운다."""
        if getattr(self, "_meta_used", False):
            self._attendees_var.set("")
        self._refresh_title_default()

    def _attendee_block(self) -> str:
        return gemini.attendee_block(self._attendees_var.get())

    # ════════════════════════════════════════════════════
    # 탭 2 : 회의 목록 (v3 — 분리뷰 + 4개 액션 버튼)
    # ════════════════════════════════════════════════════
    def _build_tab_list(self):
        parent = self._tab_list

        # 타이틀 행
        top = tk.Frame(parent, bg=BG)
        top.pack(fill="x", padx=20, pady=(12, 4))
        tk.Label(top, text="저장된 회의 목록", font=FONT_H2,
                 bg=BG, fg=TEXT).pack(side="left")
        self._btn(top, "↻ 새로고침", ACCENT,
                  self._refresh_list, w=12).pack(side="right")

        # ── PanedWindow: 트리뷰 ↔ 내용보기 세로 드래그 ──
        paned = ttk.PanedWindow(parent, orient="vertical")
        paned.pack(fill="both", expand=True, padx=20, pady=(0, 8))

        # ─ 상단 패널: Treeview + 세로 스크롤바 ──────────
        tree_frame = tk.Frame(paned, bg=BG)

        tree_sb = ttk.Scrollbar(tree_frame, orient="vertical")
        tree_sb.pack(side="right", fill="y")

        cols = ("날짜", "파일명", "녹음", "STT", "요약", "Drive")
        self._tree = ttk.Treeview(tree_frame, columns=cols,
                                  show="headings",
                                  yscrollcommand=tree_sb.set)
        tree_sb.config(command=self._tree.yview)

        col_w   = {"날짜": 140, "파일명": 240, "녹음": 60, "STT": 60, "요약": 60, "Drive": 70}
        col_min = {"날짜":  80, "파일명": 120, "녹음": 40, "STT": 40, "요약": 40, "Drive": 50}
        for c in cols:
            self._tree.heading(c, text=c)
            self._tree.column(c, width=col_w[c], minwidth=col_min[c],
                              anchor="center", stretch=True)

        self._tree.pack(fill="both", expand=True)
        self._tree.bind("<<TreeviewSelect>>", self._on_list_select)
        paned.add(tree_frame, weight=3)

        # ─ 하단 패널: 4개 액션 버튼 + 분리뷰(요약/STT) ──
        bot_frame = tk.Frame(paned, bg=BG)

        # 4개 액션 버튼 행
        btn_row = tk.Frame(bot_frame, bg=BG)
        btn_row.pack(fill="x", pady=(4, 2))
        self._btn(btn_row, "📄 전체 보기", ACCENT,
                  self._view_meeting_full, w=12).pack(side="left", padx=4)
        self._btn(btn_row, "🖨 출력·인쇄", "#8E44AD",
                  self._print_meeting, w=12).pack(side="left", padx=4)
        self._btn(btn_row, "✏ 화자이름", "#7D6608",
                  self._rename_speaker_dialog, w=11).pack(side="left", padx=4)
        self._btn(btn_row, "📓 Obsidian", "#5B2C6F",
                  self._save_selected_to_obsidian, w=11).pack(side="left", padx=4)
        self._btn(btn_row, "📤 공유 ▼", "#16A085",
                  self._share_menu, w=11).pack(side="left", padx=4)
        self._btn(btn_row, "🔬 정밀 재변환", "#B9770E",
                  self._precise_redo_dialog, w=13).pack(side="left", padx=4)
        self._btn(btn_row, "🔍 찾기/바꾸기", "#2E86C1",
                  self._find_replace_dialog, w=13).pack(side="left", padx=4)
        self._btn(btn_row, "🗑 삭제", DANGER,
                  self._delete_meeting, w=10).pack(side="left", padx=4)

        # 선택한 회의의 녹음파일 바로 청취 (v4.0.5)
        self._list_player = audio_player.AudioPlayerWidget(
            tk, ttk, bot_frame, bg=BG, accent=ACCENT,
            text_light=TEXT_LIGHT, font_small=FONT_SMALL,
            on_share=self._share_audio_file)
        self._list_player.pack(fill="x", pady=(0, 4))

        # 요약 / STT 분리 탭바
        self._detail_nb = ttk.Notebook(bot_frame, style="Detail.TNotebook")
        self._detail_nb.pack(fill="both", expand=True, pady=(4, 0))

        self._sum_detail_frame  = tk.Frame(self._detail_nb, bg=CARD_BG)
        self._stt_detail_frame  = tk.Frame(self._detail_nb, bg=CARD_BG)
        self._detail_nb.add(self._sum_detail_frame,  text="  📋 회의록 요약  ")
        self._detail_nb.add(self._stt_detail_frame,  text="  📝 STT 원문  ")

        self._sum_detail_box = scrolledtext.ScrolledText(
            self._sum_detail_frame, font=FONT_BODY, wrap="word",
            bg=CARD_BG, relief="flat", bd=0)
        self._sum_detail_box.pack(fill="both", expand=True)

        self._stt_detail_box = scrolledtext.ScrolledText(
            self._stt_detail_frame, font=FONT_BODY, wrap="word",
            bg=CARD_BG, relief="flat", bd=0)
        self._stt_detail_box.pack(fill="both", expand=True)

        # 하위 호환용 alias (구 코드에서 _detail_box 참조)
        self._detail_box = self._sum_detail_box

        paned.add(bot_frame, weight=2)

    # ════════════════════════════════════════════════════
    # 탭 3 : 설정
    # ════════════════════════════════════════════════════
    def _build_tab_settings(self):
        parent = self._tab_cfg

        canvas = tk.Canvas(parent, bg=BG, highlightthickness=0)
        sb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(fill="both", expand=True)

        inner = tk.Frame(canvas, bg=BG)
        cwin  = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(cwin, width=e.width))
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        # 마우스 휠 스크롤 (탭 3)
        def _on_cfg_scroll(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _on_cfg_scroll))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

        pad = {"padx": 20, "pady": 8}

        # ─ 버전 / 업데이트 ───────────────────────────────
        self._card(inner, "🔄 버전 / 업데이트").pack(fill="x", **pad)
        upd_card = self._last_card
        upd_row = tk.Frame(upd_card, bg=CARD_BG)
        upd_row.pack(fill="x")
        tk.Label(upd_row, text=f"현재 버전: v{APP_VERSION}", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(side="left")
        self._btn(upd_row, "업데이트 확인", ACCENT,
                  lambda: self._start_update_check(manual=True), w=14).pack(side="left", padx=12)

        # ─ Gemini API ───────────────────────────────────
        self._card(inner, "🤖 Gemini API 설정").pack(fill="x", **pad)
        gem_card = self._last_card

        tk.Label(gem_card, text="Gemini API 키:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(anchor="w")
        self._gem_key_var = tk.StringVar(value=self._cfg.get("gemini_api_key", ""))
        gem_entry_row = tk.Frame(gem_card, bg=CARD_BG)
        gem_entry_row.pack(fill="x", pady=4)
        self._gem_entry = tk.Entry(
            gem_entry_row, textvariable=self._gem_key_var,
            width=52, font=FONT_BODY, show="*")
        self._gem_entry.pack(side="left")
        self._gem_show = False
        self._btn(gem_entry_row, "👁", TEXT_LIGHT,
                  self._toggle_gem_key_vis, w=3).pack(side="left", padx=4)

        gem_btn_row = tk.Frame(gem_card, bg=CARD_BG)
        gem_btn_row.pack(pady=6)
        self._btn(gem_btn_row, "저장", ACCENT,
                  self._save_gem_key, w=8).pack(side="left", padx=4)
        self._btn(gem_btn_row, "연결 테스트", SUCCESS,
                  self._test_gem, w=12).pack(side="left", padx=4)
        self._btn(gem_btn_row, "📋 발급 방법", TEXT_LIGHT,
                  self._show_api_guide, w=12).pack(side="left", padx=4)
        self._gem_status_var = tk.StringVar(value="")
        tk.Label(gem_card, textvariable=self._gem_status_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack()
        tk.Label(gem_card,
                 text="▶ aistudio.google.com 에서 무료 API 키를 발급받으세요.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(4, 0))

        # ─ CLOVA Speech API ─────────────────────────────
        self._card(inner, "🎤 CLOVA Speech API 설정 (NAVER Cloud)").pack(fill="x", **pad)
        clova_card = self._last_card

        tk.Label(clova_card,
                 text="Gemini STT 타임아웃 문제 해소 — 한국어 특화 STT (CER ~9.5%)",
                 font=FONT_SMALL, bg=CARD_BG, fg=SUCCESS).pack(anchor="w", pady=(0, 6))

        # Invoke URL
        tk.Label(clova_card, text="Invoke URL:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(anchor="w")
        self._clova_id_var = tk.StringVar(value=self._cfg.get("clova_invoke_url", ""))
        clova_id_row = tk.Frame(clova_card, bg=CARD_BG)
        clova_id_row.pack(fill="x", pady=(2, 4))
        self._clova_id_entry = tk.Entry(
            clova_id_row, textvariable=self._clova_id_var,
            width=52, font=FONT_BODY)
        self._clova_id_entry.pack(side="left")
        self._clova_id_show = True   # URL은 항상 표시

        # Secret Key
        tk.Label(clova_card, text="Secret Key:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(anchor="w")
        self._clova_secret_var = tk.StringVar(value=self._cfg.get("clova_secret_key", ""))
        clova_sec_row = tk.Frame(clova_card, bg=CARD_BG)
        clova_sec_row.pack(fill="x", pady=(2, 6))
        self._clova_secret_entry = tk.Entry(
            clova_sec_row, textvariable=self._clova_secret_var,
            width=52, font=FONT_BODY, show="*")
        self._clova_secret_entry.pack(side="left")
        self._clova_secret_show = False
        self._btn(clova_sec_row, "👁", TEXT_LIGHT,
                  self._toggle_clova_secret_vis, w=3).pack(side="left", padx=4)

        # STT 기본 엔진 선택
        stt_eng_row = tk.Frame(clova_card, bg=CARD_BG)
        stt_eng_row.pack(fill="x", pady=(0, 4))
        tk.Label(stt_eng_row, text="기본 STT 엔진:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(side="left")
        self._stt_engine_var = tk.StringVar(value=self._cfg.get("stt_engine", "gemini"))
        tk.Radiobutton(stt_eng_row, text="Gemini",
                       variable=self._stt_engine_var, value="gemini",
                       bg=CARD_BG, font=FONT_BODY, activebackground=CARD_BG,
                       command=self._save_stt_engine).pack(side="left", padx=(10, 4))
        tk.Radiobutton(stt_eng_row, text="CLOVA Speech (권장)",
                       variable=self._stt_engine_var, value="clova",
                       bg=CARD_BG, font=FONT_BODY, activebackground=CARD_BG,
                       command=self._save_stt_engine).pack(side="left", padx=4)
        tk.Radiobutton(stt_eng_row, text="ChatGPT (Whisper)",
                       variable=self._stt_engine_var, value="chatgpt",
                       bg=CARD_BG, font=FONT_BODY, activebackground=CARD_BG,
                       command=self._save_stt_engine).pack(side="left", padx=4)

        clova_btn_row = tk.Frame(clova_card, bg=CARD_BG)
        clova_btn_row.pack(pady=4)
        self._btn(clova_btn_row, "저장", ACCENT,
                  self._save_clova_keys, w=8).pack(side="left", padx=4)
        self._btn(clova_btn_row, "연결 테스트", SUCCESS,
                  self._test_clova, w=12).pack(side="left", padx=4)
        self._btn(clova_btn_row, "🌐 NCP 콘솔", TEXT_LIGHT,
                  lambda: __import__("webbrowser").open(
                      "https://console.ncloud.com/ai-service/clovaSpeech"),
                  w=12).pack(side="left", padx=4)

        self._clova_status_var = tk.StringVar(value="")
        tk.Label(clova_card, textvariable=self._clova_status_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack()
        tk.Label(clova_card,
                 text="▶ console.ncloud.com → AI Service → CLOVA Speech에서 API 키를 발급받으세요.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(4, 0))
        tk.Label(clova_card,
                 text="  장시간 회의 녹음도 청크 분할로 안정적 처리 (타임아웃 없음)",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")

        # ─ Claude API ───────────────────────────────────
        self._card(inner, "🤖 Claude API 설정 (Anthropic)").pack(fill="x", **pad)
        cl_card = self._last_card

        tk.Label(cl_card, text="Claude API 키:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(anchor="w")
        self._cl_key_var = tk.StringVar(value=self._cfg.get("claude_api_key", ""))
        cl_entry_row = tk.Frame(cl_card, bg=CARD_BG)
        cl_entry_row.pack(fill="x", pady=4)
        self._cl_entry = tk.Entry(
            cl_entry_row, textvariable=self._cl_key_var,
            width=52, font=FONT_BODY, show="*")
        self._cl_entry.pack(side="left")
        self._cl_show = False
        self._btn(cl_entry_row, "👁", TEXT_LIGHT,
                  self._toggle_cl_key_vis, w=3).pack(side="left", padx=4)

        cl_btn_row = tk.Frame(cl_card, bg=CARD_BG)
        cl_btn_row.pack(pady=6)
        self._btn(cl_btn_row, "저장", ACCENT,
                  self._save_cl_key, w=8).pack(side="left", padx=4)
        self._btn(cl_btn_row, "연결 테스트", SUCCESS,
                  self._test_cl, w=12).pack(side="left", padx=4)
        self._cl_status_var = tk.StringVar(value="")
        tk.Label(cl_card, textvariable=self._cl_status_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack()
        tk.Label(cl_card,
                 text="▶ console.anthropic.com 에서 API 키를 발급받으세요.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(4, 0))
        tk.Label(cl_card,
                 text="  입력 시 변환 옵션에서 'Claude' 엔진을 선택할 수 있습니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")

        # ─ ChatGPT API ──────────────────────────────────
        self._card(inner, "🤖 ChatGPT API 설정 (OpenAI)").pack(fill="x", **pad)
        gpt_card = self._last_card

        tk.Label(gpt_card, text="OpenAI API 키:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(anchor="w")
        self._gpt_key_var = tk.StringVar(value=self._cfg.get("chatgpt_api_key", ""))
        gpt_entry_row = tk.Frame(gpt_card, bg=CARD_BG)
        gpt_entry_row.pack(fill="x", pady=4)
        self._gpt_entry = tk.Entry(
            gpt_entry_row, textvariable=self._gpt_key_var,
            width=52, font=FONT_BODY, show="*")
        self._gpt_entry.pack(side="left")
        self._gpt_show = False
        self._btn(gpt_entry_row, "👁", TEXT_LIGHT,
                  self._toggle_gpt_key_vis, w=3).pack(side="left", padx=4)

        gpt_btn_row = tk.Frame(gpt_card, bg=CARD_BG)
        gpt_btn_row.pack(pady=6)
        self._btn(gpt_btn_row, "저장", ACCENT,
                  self._save_gpt_key, w=8).pack(side="left", padx=4)
        self._btn(gpt_btn_row, "연결 테스트", SUCCESS,
                  self._test_gpt, w=12).pack(side="left", padx=4)
        self._btn(gpt_btn_row, "🌐 platform.openai.com", TEXT_LIGHT,
                  lambda: webbrowser.open("https://platform.openai.com/api-keys"),
                  w=22).pack(side="left", padx=4)

        # 회의록 요약 API 선택
        ttk.Separator(gpt_card).pack(fill="x", pady=(8, 4))
        sum_api_row = tk.Frame(gpt_card, bg=CARD_BG)
        sum_api_row.pack(fill="x", pady=4)
        tk.Label(sum_api_row, text="회의록 요약 API:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT).pack(side="left")
        self._summary_engine_var = tk.StringVar(
            value=self._cfg.get("summary_engine", "gemini"))
        for label, val in [("Gemini", "gemini"), ("Claude", "claude"), ("ChatGPT", "chatgpt")]:
            has_key = bool(self._cfg.get({
                "gemini": "gemini_api_key",
                "claude": "claude_api_key",
                "chatgpt": "chatgpt_api_key"
            }[val], "").strip())
            state = "normal"
            tk.Radiobutton(sum_api_row, text=label,
                           variable=self._summary_engine_var, value=val,
                           bg=CARD_BG, font=FONT_BODY, activebackground=CARD_BG,
                           command=self._save_summary_engine).pack(side="left", padx=(10, 2))

        self._gpt_status_var = tk.StringVar(value="")
        tk.Label(gpt_card, textvariable=self._gpt_status_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack()
        tk.Label(gpt_card,
                 text="▶ platform.openai.com → API Keys에서 키를 발급받으세요.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(4, 0))
        tk.Label(gpt_card,
                 text="  입력 시 STT 엔진과 AI 요약 엔진에서 'ChatGPT' 선택 가능",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")

        # ─ 인명·호칭 사전 (v4.1.5) ───────────────────────
        self._fold_card(inner, "👤 인명·호칭 사전").pack(fill="x", **pad)
        ng_card = self._last_card
        tk.Label(ng_card, text="자주 나오는 인물의 올바른 표기와 역할을 한 줄씩 적어 두면 문맥 교정·요약에 항상 반영됩니다. (매번 입력 불필요)",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT, wraplength=620, justify="left").pack(anchor="w")
        tk.Label(ng_card, text="예)  김진호 사장 — 케이런 사장 (STT에서 김진우로 잘못 나옴)",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")
        self._ng_text = scrolledtext.ScrolledText(
            ng_card, height=6, font=FONT_BODY, wrap="word", bg="#FAFAFA", relief="solid", bd=1)
        self._ng_text.insert("1.0", self._cfg.get("name_glossary", ""))
        self._ng_text.pack(fill="x", pady=4)
        self._btn(ng_card, "저장", ACCENT, self._save_name_glossary, w=8).pack(anchor="w", padx=4)

        if self._parish:
            # ─ 본당 조직도 ──────────────────────────────────
            self._fold_card(inner, "⛪ 본당 조직도 (본당·단체회의 인명 참고)").pack(fill="x", **pad)
            ro_card = self._last_card
            self._roster_text = scrolledtext.ScrolledText(
                ro_card, height=6, font=FONT_BODY, wrap="word", bg="#FAFAFA", relief="solid", bd=1)
            self._roster_text.insert("1.0", self._cfg.get("parish_roster", ""))
            self._roster_text.pack(fill="x", pady=4)
            self._btn(ro_card, "저장", ACCENT, self._save_parish_roster, w=8).pack(anchor="w", padx=4)
            tk.Label(ro_card, text="예) 재정관리위원장 홍길동 안드레아 · 이 PC에만 저장되며 본당·단체회의 양식에만 씁니다.",
                     font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")

        # ─ Google Drive 설정 (A방식) ─────────────────────
        self._card(inner, "☁ Google Drive 자동 업로드 설정").pack(fill="x", **pad)
        drv_card = self._last_card

        # 설명 텍스트
        tk.Label(drv_card,
                 text="각 사용자가 본인의 Google Cloud 프로젝트에서 OAuth 자격증명을 발급하여 사용합니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT, wraplength=820, justify="left"
                 ).pack(anchor="w", pady=(0, 6))

        # 상태 표시
        self._drive_status_var = tk.StringVar(value="")
        self._drive_status_lbl = tk.Label(drv_card, textvariable=self._drive_status_var,
                                          font=FONT_BODY, bg=CARD_BG, fg=TEXT_LIGHT)
        self._drive_status_lbl.pack(anchor="w", pady=(0, 4))
        self._refresh_drive_status()

        # 자격증명 파일 행
        cred_row = tk.Frame(drv_card, bg=CARD_BG)
        cred_row.pack(fill="x", pady=(0, 4))
        tk.Label(cred_row, text="OAuth 자격증명 파일:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, width=20, anchor="w").pack(side="left")
        self._cred_file_var = tk.StringVar(
            value=str(config.CREDENTIALS_FILE) if config.CREDENTIALS_FILE.exists()
            else "(파일 없음)")
        tk.Label(cred_row, textvariable=self._cred_file_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(side="left", padx=4)
        self._btn(cred_row, "📂 파일 선택", ACCENT,
                  self._browse_credentials_file, w=12).pack(side="right")

        # 버튼 행
        drv_btn_row = tk.Frame(drv_card, bg=CARD_BG)
        drv_btn_row.pack(pady=4)
        self._btn(drv_btn_row, "🔐 Google 인증", SUCCESS,
                  self._drive_authenticate, w=14).pack(side="left", padx=4)
        self._btn(drv_btn_row, "🔓 연결 해제", DANGER,
                  self._drive_revoke, w=12).pack(side="left", padx=4)
        self._btn(drv_btn_row, "📋 설정 방법", TEXT_LIGHT,
                  self._show_drive_setup_guide, w=12).pack(side="left", padx=4)
        self._btn(drv_btn_row, "🌐 Google Cloud", TEXT_LIGHT,
                  lambda: webbrowser.open(
                      "https://console.cloud.google.com/apis/credentials"),
                  w=14).pack(side="left", padx=4)

        ttk.Separator(drv_card).pack(fill="x", pady=(8, 6))
        tk.Label(drv_card, text="📁 구글동기화 폴더 설정",
                 font=FONT_H2, bg=CARD_BG, fg=TEXT).pack(anchor="w", pady=(0, 4))

        # MP3 폴더 행
        mp3_row = tk.Frame(drv_card, bg=CARD_BG)
        mp3_row.pack(fill="x", pady=(0, 4))
        tk.Label(mp3_row, text="녹음(MP3) 폴더명:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, width=18, anchor="w").pack(side="left")
        self._drv_mp3_name_var = tk.StringVar(
            value=self._cfg.get("drive_mp3_folder_name", "녹음파일"))
        tk.Entry(mp3_row, textvariable=self._drv_mp3_name_var,
                 width=18, font=FONT_BODY).pack(side="left", padx=(0, 6))
        self._drv_mp3_id_var = tk.StringVar(
            value=self._cfg.get("drive_mp3_folder_id", ""))
        tk.Label(mp3_row, text="ID:", font=FONT_SMALL,
                 bg=CARD_BG, fg=TEXT_LIGHT).pack(side="left")
        tk.Entry(mp3_row, textvariable=self._drv_mp3_id_var,
                 width=20, font=FONT_SMALL, fg=TEXT_LIGHT).pack(side="left", padx=(2, 6))
        self._btn(mp3_row, "📁 생성/찾기", ACCENT,
                  self._ensure_mp3_folder, w=10).pack(side="left")

        # TXT 폴더 행
        txt_row = tk.Frame(drv_card, bg=CARD_BG)
        txt_row.pack(fill="x", pady=(0, 4))
        tk.Label(txt_row, text="요약(TXT) 폴더명:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, width=18, anchor="w").pack(side="left")
        self._drv_txt_name_var = tk.StringVar(
            value=self._cfg.get("drive_txt_folder_name", "회의록(요약)"))
        tk.Entry(txt_row, textvariable=self._drv_txt_name_var,
                 width=18, font=FONT_BODY).pack(side="left", padx=(0, 6))
        self._drv_txt_id_var = tk.StringVar(
            value=self._cfg.get("drive_txt_folder_id", ""))
        tk.Label(txt_row, text="ID:", font=FONT_SMALL,
                 bg=CARD_BG, fg=TEXT_LIGHT).pack(side="left")
        tk.Entry(txt_row, textvariable=self._drv_txt_id_var,
                 width=20, font=FONT_SMALL, fg=TEXT_LIGHT).pack(side="left", padx=(2, 6))
        self._btn(txt_row, "📁 생성/찾기", ACCENT,
                  self._ensure_txt_folder, w=10).pack(side="left")

        # 폴더 상태 레이블 + 일괄 저장
        self._drv_folder_status_var = tk.StringVar(value="")
        tk.Label(drv_card, textvariable=self._drv_folder_status_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")
        folder_btn_row = tk.Frame(drv_card, bg=CARD_BG)
        folder_btn_row.pack(anchor="w", pady=(4, 2))
        self._btn(folder_btn_row, "폴더 설정 저장", ACCENT,
                  self._save_drive_folder_settings, w=14).pack(side="left", padx=4)
        self._btn(folder_btn_row, "🚀 두 폴더 한번에 생성", SUCCESS,
                  self._ensure_both_folders, w=18).pack(side="left", padx=4)

        tk.Label(drv_card,
                 text="  ↑ Google 인증 후 위 버튼으로 내 Drive에 폴더를 자동 생성/연결하세요.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(0, 4))

        ttk.Separator(drv_card).pack(fill="x", pady=(4, 6))

        # 자동 업로드 체크
        auto_row = tk.Frame(drv_card, bg=CARD_BG)
        auto_row.pack(anchor="w", pady=(4, 0))
        self._drive_auto_var = tk.BooleanVar(
            value=self._cfg.get("drive_auto_upload", True))
        tk.Checkbutton(auto_row,
                       text="변환 완료 후 Google Drive에 자동 업로드",
                       variable=self._drive_auto_var, bg=CARD_BG, font=FONT_BODY,
                       activebackground=CARD_BG,
                       command=self._save_drive_auto_setting).pack(side="left")

        # ─ 저장 경로 설정 (v3 — 3폴더 독립 구조) ─────────
        self._card(inner, "📁 PC 저장 폴더 설정").pack(fill="x", **pad)
        path_card = self._last_card

        tk.Label(path_card,
                 text="각 폴더의 저장 경로를 독립적으로 지정할 수 있습니다. (📂 찾아보기로 전체 경로 선택)",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(0, 8))

        for _lbl, _cfg_key, _default_dir in [
            ("① MP3 녹음파일",  "mp3_full_path",  str(config.MP3_SAVE_DIR)),
            ("② STT 변환본",    "stt_full_path",  str(config.STT_SAVE_DIR)),
            ("③ 회의록 요약",   "sum_full_path",  str(config.SUMMARY_SAVE_DIR)),
        ]:
            _row = tk.Frame(path_card, bg=CARD_BG)
            _row.pack(fill="x", pady=4)
            tk.Label(_row, text=_lbl + ":", font=FONT_BODY,
                     bg=CARD_BG, fg=TEXT, width=14, anchor="w").pack(side="left")
            _var = tk.StringVar(value=self._cfg.get(_cfg_key, _default_dir))
            tk.Entry(_row, textvariable=_var, font=FONT_SMALL, width=34,
                     state="readonly").pack(side="left", padx=4)

            def _make_browse(v=_var, k=_cfg_key):
                def _browse():
                    d = filedialog.askdirectory(title="폴더 선택", initialdir=v.get())
                    if d:
                        v.set(d)
                        self._cfg[k] = d
                        config.save_config(self._cfg)
                        config.reload_paths()
                return _browse
            self._btn(_row, "📂 찾아보기", ACCENT, _make_browse(), w=10).pack(side="left", padx=2)

        # 하위 호환 stub 속성 (다른 메서드 참조 대비)
        self._rec_dir_var    = tk.StringVar(value=str(config.RECORDING_BASE))
        self._mp3_sub_var    = tk.StringVar()
        self._stt_sub_var    = tk.StringVar()
        self._sum_sub_var    = tk.StringVar()
        self._audio_sub_var  = self._mp3_sub_var
        self._mp3_path_lbl   = tk.Label(path_card, bg=CARD_BG)
        self._stt_path_lbl   = tk.Label(path_card, bg=CARD_BG)
        self._sum_path_lbl   = tk.Label(path_card, bg=CARD_BG)
        self._audio_path_lbl = self._mp3_path_lbl

        appdata_row = tk.Frame(path_card, bg=CARD_BG)
        appdata_row.pack(fill="x", pady=(6, 2))
        tk.Label(appdata_row, text="앱 데이터:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, width=14, anchor="w").pack(side="left")
        tk.Label(appdata_row, text=str(config.APP_DATA_DIR),
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(side="left")

        # ─ Obsidian 연동 설정 ────────────────────────────
        self._card(inner, "📓 Obsidian 연동 설정").pack(fill="x", **pad)
        obs_card = self._last_card

        tk.Label(obs_card,
                 text="회의록 완료 후 Obsidian 볼트 폴더에 자동으로 노트를 생성합니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(0, 6))

        # 자동 저장 체크박스
        self._obs_auto_var = tk.BooleanVar(value=self._cfg.get("obsidian_auto_save", True))
        tk.Checkbutton(obs_card,
                       text="✅ 회의록 완료 후 Obsidian에 자동 저장",
                       variable=self._obs_auto_var, bg=CARD_BG, font=FONT_BODY,
                       activebackground=CARD_BG,
                       command=lambda: self._save_obs_setting()).pack(anchor="w", pady=(0, 4))

        # Obsidian 경로 설정
        obs_path_row = tk.Frame(obs_card, bg=CARD_BG)
        obs_path_row.pack(fill="x", pady=2)
        tk.Label(obs_path_row, text="저장 폴더:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, width=10, anchor="w").pack(side="left")
        self._obs_dir_var = tk.StringVar(
            value=self._cfg.get("obsidian_meeting_dir",
                                r"C:\Users\anton\Documents\Obsidian_KRUN_Antonio\08_회의록"))
        tk.Entry(obs_path_row, textvariable=self._obs_dir_var,
                 font=FONT_SMALL, width=38, state="readonly").pack(side="left", padx=4)

        def _browse_obs():
            d = filedialog.askdirectory(title="Obsidian 회의록 폴더 선택",
                                        initialdir=self._obs_dir_var.get())
            if d:
                self._obs_dir_var.set(d)
                self._save_obs_setting()
        self._btn(obs_path_row, "📂 찾아보기", ACCENT, _browse_obs, w=10).pack(side="left", padx=2)

        tk.Label(obs_card,
                 text="※ 저장 파일명 형식: YYMMDD 기업명 IR.md  (예: 260408 서메어 IR.md)",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(4, 0))

        # ─ 예비검토보고서 엔진 ───────────────────────────
        self._card(inner, "📑 예비검토보고서 엔진 경로").pack(fill="x", **pad)
        pre_card = self._last_card

        tk.Label(pre_card,
                 text="예비검토보고서 탭이 사용할 엔진(Prescreening_Report 저장소) 위치입니다.\n"
                      "엔진을 앱에 복사하지 않고 저장소에서 직접 불러오므로, 스킬을 개선하면 "
                      "앱을 다시 빌드하지 않아도 반영됩니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT, justify="left").pack(anchor="w", pady=(0, 6))

        pre_row = tk.Frame(pre_card, bg=CARD_BG)
        pre_row.pack(fill="x", pady=2)
        tk.Label(pre_row, text="엔진 폴더:", font=FONT_BODY,
                 bg=CARD_BG, fg=TEXT, width=10, anchor="w").pack(side="left")
        self._pre_dir_var = tk.StringVar(
            value=self._cfg.get("prescreen_home", prescreen_tab.DEFAULT_ENGINE_HOME))
        tk.Entry(pre_row, textvariable=self._pre_dir_var,
                 font=FONT_SMALL, width=38, state="readonly").pack(side="left", padx=4)

        self._pre_state_var = tk.StringVar()

        def _refresh_pre_state():
            ok = prescreen_tab.engine_available(self._cfg)
            self._pre_state_var.set("✅ 엔진 확인됨" if ok
                                    else "⚠️ 엔진 없음 — engine/runner.py 를 찾지 못했습니다")

        def _browse_pre():
            d = filedialog.askdirectory(title="Prescreening_Report 저장소 폴더 선택",
                                        initialdir=self._pre_dir_var.get())
            if d:
                self._pre_dir_var.set(d)
                self._cfg["prescreen_home"] = d
                config.save_config(self._cfg)
                _refresh_pre_state()
                messagebox.showinfo("저장됨",
                                    "엔진 경로를 저장했습니다.\n앱을 다시 시작하면 탭에 반영됩니다.")
        self._btn(pre_row, "📂 찾아보기", ACCENT, _browse_pre, w=10).pack(side="left", padx=2)

        _refresh_pre_state()
        tk.Label(pre_card, textvariable=self._pre_state_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(4, 0))

        # ─ 로컬 프린터 설정 ──────────────────────────────
        self._card(inner, "🖨 로컬 프린터 설정").pack(fill="x", **pad)
        net_card = self._last_card

        tk.Label(net_card,
                 text="PC에 연결된 프린터를 선택하여 기본 인쇄 프린터로 지정합니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w", pady=(0, 4))

        self._default_printer_var = tk.StringVar(value="프린터 목록 로딩 중...")
        tk.Label(net_card, textvariable=self._default_printer_var,
                 font=FONT_BODY, bg=CARD_BG, fg=SUCCESS).pack(anchor="w", pady=(0, 4))

        prt_list_frame = tk.Frame(net_card, bg=CARD_BG)
        prt_list_frame.pack(fill="x", pady=4)
        self._printer_listbox = tk.Listbox(
            prt_list_frame, height=5, font=FONT_BODY,
            selectmode="single", relief="solid", bd=1,
            bg="#FAFAFA", fg=TEXT)
        prt_sb = ttk.Scrollbar(prt_list_frame, orient="vertical",
                                command=self._printer_listbox.yview)
        self._printer_listbox.configure(yscrollcommand=prt_sb.set)
        self._printer_listbox.pack(side="left", fill="x", expand=True)
        prt_sb.pack(side="right", fill="y")

        prt_btn_row = tk.Frame(net_card, bg=CARD_BG)
        prt_btn_row.pack(pady=6)
        self._btn(prt_btn_row, "🔄 목록 새로고침", ACCENT,
                  self._refresh_printer_list, w=14).pack(side="left", padx=4)
        self._btn(prt_btn_row, "✅ 기본 프린터로 설정", SUCCESS,
                  self._set_default_printer, w=18).pack(side="left", padx=4)

        self._net_printer_status_var = tk.StringVar(value="")
        tk.Label(net_card, textvariable=self._net_printer_status_var,
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(anchor="w")

        # 하위 호환 stub 변수
        self._net_printer_ip_var   = tk.StringVar()
        self._net_printer_name_var = tk.StringVar()

        self.after(300, self._refresh_printer_list)

    # ════════════════════════════════════════════════════
    # 첫 실행 마법사
    # ════════════════════════════════════════════════════
    def _show_first_run_wizard(self):
        """API 키 없을 때 첫 실행 설정 마법사"""
        dlg = tk.Toplevel(self)
        dlg.title("🎙 처음 오셨군요!  빠른 초기 설정")
        dlg.resizable(False, False)
        dlg.grab_set()
        dlg.focus_set()

        # 창 가운데 배치
        self.update_idletasks()
        w, h = 540, 540
        x = self.winfo_x() + self.winfo_width() // 2 - w // 2
        y = self.winfo_y() + self.winfo_height() // 2 - h // 2
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.configure(bg=CARD_BG)

        # 타이틀
        tk.Label(dlg, text=f"🎙 {APP_NAME} 초기 설정",
                 font=FONT_TITLE, bg=CARD_BG, fg=TEXT).pack(pady=(20, 4))
        tk.Label(dlg, text="아래 정보를 입력하면 바로 사용 가능합니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack()
        ttk.Separator(dlg).pack(fill="x", padx=20, pady=12)

        # ─ Step 1: Gemini API 키 ───────────────────────
        frm1 = tk.LabelFrame(dlg, text="  Step 1. Gemini API 키 (필수)  ",
                              font=FONT_BODY, bg=CARD_BG, fg=TEXT, padx=14, pady=10)
        frm1.pack(fill="x", padx=20, pady=(0, 8))

        entry_row = tk.Frame(frm1, bg=CARD_BG)
        entry_row.pack(fill="x")
        wiz_key_var = tk.StringVar(value=self._cfg.get("gemini_api_key", ""))
        wiz_entry = tk.Entry(entry_row, textvariable=wiz_key_var,
                             width=36, font=FONT_BODY, show="*")
        wiz_entry.pack(side="left")

        wiz_show = [False]
        def _toggle_vis():
            wiz_show[0] = not wiz_show[0]
            wiz_entry.config(show="" if wiz_show[0] else "*")
        self._btn(entry_row, "👁", TEXT_LIGHT, _toggle_vis, w=3).pack(side="left", padx=4)

        guide_row = tk.Frame(frm1, bg=CARD_BG)
        guide_row.pack(fill="x", pady=(6, 0))
        self._btn(guide_row, "📋 발급 방법 보기", TEXT_LIGHT,
                  self._show_api_guide, w=16).pack(side="left")
        self._btn(guide_row, "🌐 aistudio.google.com", ACCENT,
                  lambda: webbrowser.open("https://aistudio.google.com/apikey"),
                  w=22).pack(side="left", padx=8)

        # ─ Step 2: 저장 폴더 ───────────────────────────
        frm2 = tk.LabelFrame(dlg, text="  Step 2. 녹음 저장 폴더  ",
                              font=FONT_BODY, bg=CARD_BG, fg=TEXT, padx=14, pady=10)
        frm2.pack(fill="x", padx=20, pady=(0, 8))

        default_dir = self._cfg.get("recording_dir",
                                    str(Path.home() / "Documents" / "Meeting recording"))
        wiz_dir_var = tk.StringVar(value=default_dir)
        dir_row = tk.Frame(frm2, bg=CARD_BG)
        dir_row.pack(fill="x")
        tk.Entry(dir_row, textvariable=wiz_dir_var, width=36,
                 font=FONT_SMALL, state="readonly").pack(side="left")

        def _pick_dir():
            d = filedialog.askdirectory(title="녹음 저장 폴더 선택",
                                        initialdir=wiz_dir_var.get())
            if d:
                wiz_dir_var.set(d)
        self._btn(dir_row, "📂 변경", ACCENT, _pick_dir, w=8).pack(side="left", padx=6)

        # ─ Step 3: Google Drive (선택) ────────────────
        frm3 = tk.LabelFrame(dlg, text="  Step 3. Google Drive 자동 업로드 (선택)  ",
                              font=FONT_BODY, bg=CARD_BG, fg=TEXT, padx=14, pady=10)
        frm3.pack(fill="x", padx=20, pady=(0, 8))

        tk.Label(frm3,
                 text="변환 완료 후 자동으로 Google Drive에 업로드할 수 있습니다.\n"
                      "나중에 '설정' 탭에서도 구성할 수 있습니다.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT, justify="left").pack(anchor="w")

        drv_btn_row = tk.Frame(frm3, bg=CARD_BG)
        drv_btn_row.pack(fill="x", pady=(6, 0))
        self._btn(drv_btn_row, "📋 Drive 설정 방법", TEXT_LIGHT,
                  self._show_drive_setup_guide, w=18).pack(side="left")
        self._btn(drv_btn_row, "🌐 Cloud Console", TEXT_LIGHT,
                  lambda: webbrowser.open(
                      "https://console.cloud.google.com/apis/credentials"),
                  w=16).pack(side="left", padx=6)

        # ─ 버튼 ─────────────────────────────────────
        ttk.Separator(dlg).pack(fill="x", padx=20, pady=8)
        btn_row = tk.Frame(dlg, bg=CARD_BG)
        btn_row.pack(pady=4)

        def _save_and_start():
            key = wiz_key_var.get().strip()
            if not key:
                messagebox.showwarning("알림", "Gemini API 키를 입력해주세요.\n"
                                       "(aistudio.google.com에서 무료 발급 가능)",
                                       parent=dlg)
                return
            self._cfg["gemini_api_key"] = key
            self._cfg["recording_dir"] = wiz_dir_var.get()
            config.save_config(self._cfg)
            config.reload_paths()
            # 설정 탭의 Entry도 갱신
            if hasattr(self, "_gem_key_var"):
                self._gem_key_var.set(key)
            if hasattr(self, "_rec_dir_var"):
                self._rec_dir_var.set(wiz_dir_var.get())
            dlg.destroy()
            messagebox.showinfo("설정 완료", "✅ 초기 설정이 완료되었습니다!\n\n"
                                "이제 녹음/변환 탭에서 바로 시작하세요.\n\n"
                                "☁ Google Drive 연동은 '설정' 탭에서 구성하세요.")

        def _skip():
            dlg.destroy()

        self._btn(btn_row, "✅ 설정 저장 & 시작", SUCCESS,
                  _save_and_start, w=20).pack(side="left", padx=6)
        self._btn(btn_row, "나중에 설정", TEXT_LIGHT,
                  _skip, w=12).pack(side="left", padx=6)
        dlg.protocol("WM_DELETE_WINDOW", _skip)

    def _show_api_guide(self):
        """Gemini API 키 발급 상세 안내 팝업"""
        dlg = tk.Toplevel(self)
        dlg.title("📋 Gemini API 키 발급 방법")
        dlg.resizable(True, True)
        dlg.grab_set()

        self.update_idletasks()
        w, h = 540, 460
        x = self.winfo_x() + self.winfo_width() // 2 - w // 2
        y = self.winfo_y() + self.winfo_height() // 2 - h // 2
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.configure(bg=CARD_BG)

        tk.Label(dlg, text="📋 Gemini API 키 발급 방법 (무료)",
                 font=FONT_H2, bg=CARD_BG, fg=TEXT).pack(pady=(16, 4), padx=20, anchor="w")
        ttk.Separator(dlg).pack(fill="x", padx=20, pady=6)

        guide_text = (
            "① 아래 버튼 클릭 또는 aistudio.google.com 직접 접속\n\n"
            "② Google 계정으로 로그인\n\n"
            "③ 좌측 메뉴에서 'Get API key' 클릭\n\n"
            "④ 'API 키 만들기' 버튼 클릭\n\n"
            "⑤ 프로젝트 선택 (없으면 '새 프로젝트 만들기' 클릭)\n\n"
            "⑥ 생성된 API 키 복사\n\n"
            "⑦ 이 앱의 설정 탭 → Gemini API 키 입력란에 붙여넣기 → 저장\n\n"
            "────────────────────────────────\n\n"
            "✅ 무료 사용량\n"
            "   • 분당 15회 요청,  하루 1,500회 요청\n"
            "   • 회의 녹음 요약 용도로 충분한 수준\n\n"
            "⚠ 주의사항\n"
            "   • API 키는 비밀번호처럼 취급하세요\n"
            "   • 타인에게 공유하지 마세요\n"
            "   • 유출 시 aistudio.google.com에서 즉시 삭제/재발급"
        )

        txt = scrolledtext.ScrolledText(
            dlg, font=FONT_BODY, wrap="word", bg="#FAFAFA",
            relief="solid", bd=1, height=16)
        txt.pack(fill="both", expand=True, padx=20, pady=4)
        txt.insert("1.0", guide_text)
        txt.config(state="disabled")

        btn_row = tk.Frame(dlg, bg=CARD_BG)
        btn_row.pack(pady=10)
        self._btn(btn_row, "🌐 aistudio.google.com 열기", ACCENT,
                  lambda: webbrowser.open("https://aistudio.google.com/apikey"),
                  w=28).pack(side="left", padx=6)
        self._btn(btn_row, "닫기", TEXT_LIGHT,
                  dlg.destroy, w=8).pack(side="left", padx=6)

    # ════════════════════════════════════════════════════
    # 녹음 기능
    # ════════════════════════════════════════════════════
    def _refresh_mic_list(self):
        devices = rec_mod.get_available_devices()
        names   = ["기본 마이크"] + [d["name"] for d in devices]
        self._mic_cb["values"] = names
        self._mic_cb.current(0)
        self._mic_devices = devices

    def _toggle_record(self):
        if self._recorder.state == "idle":
            idx = None
            sel = self._mic_cb.current()
            if sel > 0 and hasattr(self, "_mic_devices"):
                idx = self._mic_devices[sel - 1]["index"]
            self._rec_player.clear()   # 녹음 시작 시 기존 재생 정지(장치 충돌 방지)
            self._new_source_selected()
            ok, msg = self._recorder.start_recording(device_index=idx)
            if ok:
                self._btn_rec.config(text="● 녹음 중...", bg=DANGER)
                self._btn_pause.config(state="normal")
                self._btn_stop.config(state="normal")
                self._set_sleep_prevention(True)   # 🔒 절전 방지 ON
            else:
                messagebox.showerror("오류", msg)

    def _toggle_pause(self):
        if self._recorder.state == "recording":
            self._recorder.pause_recording()
            self._btn_pause.config(text="▶ 재개")
            self._btn_rec.config(text="⏸ 일시정지 중", bg=WARNING)
        elif self._recorder.state == "paused":
            self._recorder.resume_recording()
            self._btn_pause.config(text="⏸ 일시정지")
            self._btn_rec.config(text="● 녹음 중...", bg=DANGER)

    def _stop_record(self):
        ok, result = self._recorder.stop_recording()
        self._btn_rec.config(text="● 녹음 시작", bg=ACCENT)
        self._btn_pause.config(text="⏸ 일시정지", state="disabled")
        self._btn_stop.config(state="disabled")
        self._set_sleep_prevention(False)   # 🔓 절전 방지 OFF (녹음 종료)
        if not ok:
            messagebox.showerror("오류", result)
            return

        # MP3 변환은 백그라운드 스레드에서 실행 (FFmpeg가 UI를 블록하지 않도록)
        default_name = datetime.now().strftime("%Y%m%d_%H%M%S") + "_녹음"
        self._cur_file_var.set("MP3 변환 중...")
        self._btn_rec.config(state="disabled")
        self._btn_pipeline.config(state="disabled")

        def _convert():
            ok2, out = self._recorder.save_as_mp3(
                result, str(config.MP3_SAVE_DIR), default_name)
            self.after(0, lambda: self._on_mp3_ready(ok2, out))

        threading.Thread(target=_convert, daemon=True).start()

    def _on_mp3_ready(self, ok: bool, out: str):
        """MP3 변환 완료 콜백 (메인 스레드에서 실행)"""
        self._btn_rec.config(state="normal")
        self._btn_pipeline.config(state="normal")
        if ok:
            self._current_mp3 = out
            self._cur_file_var.set(out)
            self._rec_player.load(out)
            messagebox.showinfo("녹음 완료", f"✅ 파일 저장됨:\n{out}")
        else:
            self._cur_file_var.set("(변환 실패)")
            self._rec_player.clear()
            messagebox.showerror("MP3 변환 오류", out)

    def _pick_audio_file(self):
        path = filedialog.askopenfilename(
            title="음성 파일 선택",
            filetypes=[("오디오 파일",
                        "*.mp3 *.wav *.m4a *.mp4 *.ogg *.flac"),
                       ("모든 파일", "*.*")])
        if path:
            self._new_source_selected()
            self._current_mp3 = path
            self._cur_file_var.set(path)
            self._rec_player.load(path)

    # ════════════════════════════════════════════════════
    # 자동화 파이프라인
    # ════════════════════════════════════════════════════

    # ── Obsidian 이전 회의록 링크 관리 ──────────────────────────────
    def _obs_link_add(self):
        """이전 회의록 Obsidian 링크 행 추가"""
        var = tk.StringVar()
        row = tk.Frame(self._obs_links_frame, bg=CARD_BG)
        row.pack(fill="x", pady=1)

        entry = tk.Entry(row, textvariable=var, font=FONT_SMALL, width=60,
                         bg="#FAFAFA", relief="solid", bd=1)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 4))

        def _browse():
            path = filedialog.askopenfilename(
                title="Obsidian 이전 회의록 선택",
                filetypes=[("STT·텍스트 파일", "*.txt *.md"), ("모든 파일", "*.*")],
            )
            if path:
                var.set(path)

        def _remove():
            row.destroy()
            if var in self._obs_link_vars:
                idx = self._obs_link_vars.index(var)
                self._obs_link_vars.pop(idx)
                self._obs_link_rows.pop(idx)

        self._btn(row, "📂", "#7F8C8D", _browse, w=3).pack(side="left", padx=2)
        self._btn(row, "✕", DANGER, _remove, w=3).pack(side="left", padx=2)

        self._obs_link_vars.append(var)
        self._obs_link_rows.append(row)

    def _get_obsidian_notes_content(self) -> str:
        """입력된 Obsidian 링크 경로에서 파일 내용을 읽어 문자열로 반환"""
        parts = []
        for var in self._obs_link_vars:
            path = var.get().strip()
            if not path:
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    content = f.read().strip()
                fname = os.path.basename(path)
                parts.append(f"### [{fname}]\n{content}")
            except Exception as e:
                parts.append(f"### [{path}]\n⚠ 파일 읽기 실패: {e}")
        return "\n\n".join(parts)

    def _import_txt_and_summarize(self):
        """[📎 TXT 파일 첨부] 버튼 → STT 결과 txt 불러와 요약 파이프라인 시작"""
        if self._processing:
            messagebox.showwarning("알림", "이미 처리 중입니다. 완료 후 시작해주세요.")
            return

        # ① txt 파일 선택
        path = filedialog.askopenfilename(
            title="STT 결과 TXT 파일 선택",
            filetypes=[("STT 텍스트·MD 파일", "*.txt *.md"), ("모든 파일", "*.*")],
        )
        if not path:
            return

        # ② 파일 읽기
        try:
            with open(path, "r", encoding="utf-8") as f:
                stt_text = f.read().strip()
        except UnicodeDecodeError:
            try:
                with open(path, "r", encoding="cp949") as f:
                    stt_text = f.read().strip()
            except Exception as e:
                messagebox.showerror("파일 오류", f"파일을 읽을 수 없습니다:\n{e}")
                return
        except Exception as e:
            messagebox.showerror("파일 오류", f"파일을 읽을 수 없습니다:\n{e}")
            return

        if not stt_text:
            messagebox.showwarning("알림", "파일이 비어 있습니다.")
            return

        # ③ STT 박스에 내용 표시
        self._new_source_selected()
        self._stt_box.delete("1.0", "end")
        self._stt_box.insert("1.0", stt_text)
        self._stt_text = stt_text
        self._stt_status_var.set(f"✅ TXT 불러오기 완료: {Path(path).name}  ({len(stt_text):,}자)")
        self._set_prog(self._stt_prog, 100)
        self._current_mp3 = None   # 녹음 파일 없음 (txt 첨부 모드)
        self._rec_player.clear()

        # ④ 요약 옵션 다이얼로그 (▶ 변환 시작과 동일)
        dlg = tk.Toplevel(self)
        dlg.title("요약 옵션 선택")
        dlg.resizable(False, False)
        dlg.grab_set()
        dlg.focus_set()

        self.update_idletasks()
        x = self.winfo_x() + self.winfo_width() // 2 - 250
        y = self.winfo_y() + self.winfo_height() // 2 - 230
        dlg.geometry(f"520x620+{x}+{y}")
        dlg.configure(bg=CARD_BG)

        tk.Label(dlg, text="요약 옵션 선택", font=FONT_H2,
                 bg=CARD_BG, fg=TEXT).pack(pady=(12, 2))
        tk.Label(dlg, text=f"파일: {Path(path).name}  ({len(stt_text):,}자)",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack(pady=(0, 2))
        ttk.Separator(dlg).pack(fill="x", padx=20, pady=4)

        # 요약 방식
        frm1 = tk.LabelFrame(dlg, text="  요약 방식  ", font=FONT_BODY,
                              bg=CARD_BG, fg=TEXT, padx=12, pady=6)
        frm1.pack(fill="x", padx=20, pady=4)
        sum_mode_var = tk.StringVar(value=self._pipeline_sum_mode)
        _FONT_OPT = ("맑은 고딕", 11)
        tk.Radiobutton(frm1, text="화자 중심 — 참석자별 발언 정리",
                       variable=sum_mode_var, value="speaker",
                       bg=CARD_BG, font=_FONT_OPT, activebackground=CARD_BG).pack(anchor="w", pady=1)
        tk.Radiobutton(frm1, text="다자간 협의 — 기관협의·다자간 공식회의·다자간 네트워킹",
                       variable=sum_mode_var, value="topic",
                       bg=CARD_BG, font=_FONT_OPT, activebackground=CARD_BG).pack(anchor="w", pady=1)
        tk.Radiobutton(frm1, text="회의록(업무) — 직전 투자심사 외부 미팅·투자업체 사후관리",
                       variable=sum_mode_var, value="formal_md",
                       bg=CARD_BG, font=_FONT_OPT, activebackground=CARD_BG).pack(anchor="w", pady=1)
        tk.Radiobutton(frm1, text="IR 미팅회의록 — 피투자사 IR 미팅 전문 정리",
                       variable=sum_mode_var, value="ir_md",
                       bg=CARD_BG, font=_FONT_OPT, fg=TEXT, activebackground=CARD_BG).pack(anchor="w", pady=1)
        tk.Radiobutton(frm1, text="강의 요약 — 소주제별 논리적 정리, 신앙/업무 강의 자동 적응",
                       variable=sum_mode_var, value="lecture_md",
                       bg=CARD_BG, font=_FONT_OPT, fg=TEXT, activebackground=CARD_BG).pack(anchor="w", pady=1)
        tk.Radiobutton(frm1, text="성당 강론 — 말씀 풀이·예화·생활 실천",
                       variable=sum_mode_var, value="homily",
                       bg=CARD_BG, font=_FONT_OPT, fg=TEXT, activebackground=CARD_BG).pack(anchor="w", pady=1)
        tk.Radiobutton(frm1, text="네트워킹(티타임) — 티타임·비공식 네트워킹 대화 정리",
                       variable=sum_mode_var, value="flow",
                       bg=CARD_BG, font=_FONT_OPT, fg=TEXT, activebackground=CARD_BG).pack(anchor="w", pady=1)
        tk.Radiobutton(frm1, text="전화통화 메모 — 통화 내용 주제별 요약 + 질의응답",
                       variable=sum_mode_var, value="phone",
                       bg=CARD_BG, font=_FONT_OPT, fg=TEXT, activebackground=CARD_BG).pack(anchor="w", pady=1)
        tk.Radiobutton(frm1, text="컨퍼런스/간담회 — 다수 발표자 행사·세미나·라운드테이블",
                       variable=sum_mode_var, value="conference",
                       bg=CARD_BG, font=_FONT_OPT, fg=TEXT, activebackground=CARD_BG).pack(anchor="w", pady=1)
        if self._parish:
            tk.Radiobutton(frm1, text="본당/단체 회의 — 본당 상임위·단체 등 부서/분과(비영리)",
                           variable=sum_mode_var, value="org",
                           bg=CARD_BG, font=_FONT_OPT, fg=TEXT, activebackground=CARD_BG).pack(anchor="w", pady=1)

        # AI 엔진
        frm_ai = tk.LabelFrame(dlg, text="  AI 요약 엔진  ", font=FONT_BODY,
                               bg=CARD_BG, fg=TEXT, padx=12, pady=6)
        frm_ai.pack(fill="x", padx=20, pady=4)
        ai_var = tk.StringVar(value=self._pipeline_ai_engine)
        has_claude  = bool(self._cfg.get("claude_api_key", "").strip())
        has_chatgpt = bool(self._cfg.get("chatgpt_api_key", "").strip())
        tk.Radiobutton(frm_ai, text="Gemini (Google)",
                       variable=ai_var, value="gemini",
                       bg=CARD_BG, font=FONT_BODY, activebackground=CARD_BG).pack(anchor="w")
        tk.Radiobutton(frm_ai,
                       text="Claude (Anthropic)" + ("" if has_claude else "  ← 설정 탭에서 API 키 입력"),
                       variable=ai_var, value="claude",
                       bg=CARD_BG, font=FONT_BODY, activebackground=CARD_BG,
                       state="normal" if has_claude else "disabled").pack(anchor="w")
        tk.Radiobutton(frm_ai,
                       text="ChatGPT (OpenAI)" + ("" if has_chatgpt else "  ← 설정 탭에서 API 키 입력"),
                       variable=ai_var, value="chatgpt",
                       bg=CARD_BG, font=FONT_BODY, activebackground=CARD_BG,
                       state="normal" if has_chatgpt else "disabled").pack(anchor="w")

        confirmed = {"ok": False}

        def _confirm():
            confirmed["ok"] = True
            self._pipeline_sum_mode  = sum_mode_var.get()
            self._pipeline_ai_engine = ai_var.get()
            dlg.destroy()
            self._pipeline_company_name = ""

        def _cancel():
            dlg.destroy()

        ttk.Separator(dlg).pack(fill="x", padx=20, pady=8)
        btn_row = tk.Frame(dlg, bg=CARD_BG)
        btn_row.pack(pady=10)
        b_start = self._btn(btn_row, "📋 요약 시작", "#8E44AD", _confirm, w=20)
        b_start.config(font=("맑은 고딕", 13, "bold"), pady=12)
        b_start.pack(side="left", padx=10)
        b_cancel = self._btn(btn_row, "취소", TEXT_LIGHT, _cancel, w=12)
        b_cancel.config(font=("맑은 고딕", 12), pady=12)
        b_cancel.pack(side="left", padx=8)
        dlg.protocol("WM_DELETE_WINDOW", _cancel)
        self.wait_window(dlg)

        if not confirmed["ok"]:
            return

        # ⑤ 요약 실행 (STT 단계 건너뛰고 바로 요약)
        # TXT 파일 생성시간을 dt_override로 사용
        _txt_dt = ""
        try:
            _ctime = os.path.getctime(path)
            _txt_dt = datetime.fromtimestamp(_ctime).strftime("%Y년 %m월 %d일 %H:%M")
        except Exception:
            pass

        self._processing = True
        self._cancel_event.clear()
        self._btn_pipeline.config(state="disabled")
        self._btn_txt_import.config(state="disabled")
        self._btn_cancel.config(state="normal")
        self._btn_resummarize.config(state="disabled")
        self._sum_box.delete("1.0", "end")
        self._sum_status_var.set("")
        self._save_status_var.set("처리 중...")
        self._start_pipeline_summary(stt_text, dt_override=_txt_dt)

    def _start_pipeline(self):
        """[▶ 변환 시작] 버튼 → 파이프라인 시작"""
        if not self._current_mp3:
            messagebox.showwarning("알림", "녹음하거나 파일을 선택해주세요.")
            return

        # STT 엔진 선택 여부에 따라 키 유효성 검사
        stt_eng = self._pipeline_stt_engine
        if stt_eng == "clova":
            if not (self._cfg.get("clova_invoke_url", "").strip() and
                    self._cfg.get("clova_secret_key", "").strip()):
                messagebox.showwarning("알림",
                    "설정 탭에서 CLOVA Speech API 키(Invoke URL / Secret Key)를 먼저 입력해주세요.")
                self._nb.select(2)
                return
        else:
            api_key = self._cfg.get("gemini_api_key", "")
            if not api_key:
                messagebox.showwarning("알림", "설정 탭에서 Gemini API 키를 입력해주세요.")
                self._nb.select(2)
                return
        if self._processing:
            messagebox.showwarning("알림", "이미 처리 중입니다. 완료 후 시작해주세요.")
            return

        # ① 설정 탭의 기본값을 자동 적용 (팝업 없음 — F-06 영역 A 정책)
        self._pipeline_sum_mode   = self._cfg.get("summary_mode", "topic")
        self._pipeline_ai_engine  = self._cfg.get("summary_engine", "gemini")
        self._pipeline_stt_engine = self._cfg.get("stt_engine", "clova")
        self._pipeline_rename_spk = False

        self._pipeline_company_name = ""

        mode_label_map = {
            "topic": "회의록",
            "lecture_md": "강의요약", "flow": "네트워킹(티타임)", "phone": "전화통화메모",
            "homily": "강론"
        }
        engine_label_map = {
            "gemini": "Gemini", "claude": "Claude", "chatgpt": "ChatGPT"
        }
        stt_label_map = {
            "gemini": "Gemini", "clova": "CLOVA Speech", "chatgpt": "ChatGPT(Whisper)"
        }
        mode_lbl   = mode_label_map.get(self._pipeline_sum_mode, self._pipeline_sum_mode)
        engine_lbl = engine_label_map.get(self._pipeline_ai_engine, self._pipeline_ai_engine)
        stt_lbl    = stt_label_map.get(self._pipeline_stt_engine, self._pipeline_stt_engine)
        self._stt_status_var.set(
            f"⚙ 설정 자동 적용 — STT: {stt_lbl} | 요약방식: {mode_lbl} | AI: {engine_lbl}"
            f"  (⚙ 설정 탭에서 변경)"
        )

        # ② STT 변환 시작
        self._set_sleep_prevention(True)   # 🔒 절전 방지 ON (STT 변환 시작)
        num_spk = self._spk_var.get()
        self._processing = True
        self._cancel_event.clear()
        self._btn_pipeline.config(state="disabled")
        self._btn_resummarize.config(state="disabled")
        self._btn_cancel.config(state="normal")
        self._stt_prog["value"] = 0
        self._stt_status_var.set("STT 변환 시작...")
        self._stt_box.delete("1.0", "end")
        self._sum_box.delete("1.0", "end")
        self._sum_status_var.set("")
        self._save_status_var.set("처리 중...")

        # tkinter 변수는 메인 스레드에서 미리 읽는다
        refine_context = chr(10).join(filter(None, [self._glossary_block(), self._attendee_block()]))

        def run_stt():
            # ★ v3.1.4: STT 안정화 — 네트워크성 오류 재시도 + Clova 실패 시 Gemini 자동 폴백(모바일 v3.7.20/21 대응)
            import time as _t
            gkey = self._cfg.get("gemini_api_key", "")
            engine = self._pipeline_stt_engine
            used = ""
            ok, text = False, ""

            def _is_net_err(m):
                m = (m or "").lower()
                return any(k in m for k in ("abort", "socket", "timeout", "시간 초과", "네트워크",
                    "연결", "reset", "ssl", "resolve host", "econn", "broken pipe", "connection"))

            def _do_clova():
                return clova.transcribe(
                    self._current_mp3,
                    invoke_url=self._cfg.get("clova_invoke_url", ""),
                    secret_key=self._cfg.get("clova_secret_key", ""),
                    progress_cb=lambda v: self.after(0, lambda: self._set_prog(self._stt_prog, v)),
                    num_speakers=num_spk,
                    cancel_event=self._cancel_event,
                    status_cb=lambda msg: self.after(0, lambda: self._stt_status_var.set(msg)),
                )

            def _do_gemini():
                return gemini.transcribe(
                    self._current_mp3, gkey,
                    progress_cb=lambda v: self.after(0, lambda: self._set_prog(self._stt_prog, v)),
                    num_speakers=num_spk, speaker_names={},
                    cancel_event=self._cancel_event,
                    status_cb=lambda msg: self.after(0, lambda: self._stt_status_var.set(msg)),
                )

            if engine == "clova":
                for attempt in range(1, 4):
                    if attempt > 1:
                        self.after(0, lambda a=attempt: self._stt_status_var.set(f"CLOVA STT 재시도 ({a}/3)…"))
                        _t.sleep(3 if attempt == 2 else 8)
                    try:
                        ok, text = _do_clova()
                    except Exception as e:
                        ok, text = False, f"STT 오류: {e}"
                    if ok:
                        used = "Clova"; break
                    if not _is_net_err(text):
                        break
                if not ok and gkey:  # Clova 재시도 모두 실패 + Gemini 키 있으면 자동 폴백(청크 전사)
                    self.after(0, lambda: self._stt_status_var.set("CLOVA 실패 → Gemini STT로 자동 전환(청크)…"))
                    try:
                        ok, text = _do_gemini()
                    except Exception as e:
                        ok, text = False, f"STT 오류: {e}"
                    if ok:
                        used = "Gemini (Clova 실패 자동 폴백)"
            else:
                try:
                    ok, text = _do_gemini()
                except Exception as e:
                    ok, text = False, f"STT 오류: {e}"
                if ok:
                    used = f"Gemini ({getattr(gemini, 'LAST_STT_MODEL', '') or 'gemini'})"
                elif (self._cfg.get("clova_invoke_url", "") and self._cfg.get("clova_secret_key", "")
                      and not self._cancel_event.is_set()):
                    # Gemini 모든 시도 실패 → Clova 자동 폴백
                    self.after(0, lambda: self._stt_status_var.set("Gemini 실패 → CLOVA STT로 자동 전환…"))
                    try:
                        ok, text = _do_clova()
                    except Exception as e:
                        ok, text = False, f"STT 오류: {e}"
                    if ok:
                        used = "Clova (Gemini 실패 자동 폴백)"

            # ★ v4.1.3: STT 후 텍스트 문맥 교정(오인식 단어만 수정) — 음성 재전사 없이 수십 초.
            #   실패하면 원문을 그대로 쓰되 사유를 화면·엔진 표기에 드러낸다(조용한 대체 금지).
            if ok and gkey and self._cfg.get("stt_refine", True) and not self._cancel_event.is_set():
                self.after(0, lambda: self._stt_status_var.set("STT 문맥 교정 중..."))
                try:
                    rok, rtext = gemini.refine_transcript(
                        text, gkey, context=refine_context, cancel_event=self._cancel_event, fix_speakers=True,
                        status_cb=lambda msg: self.after(0, lambda: self._stt_status_var.set(msg)))
                except Exception as e:
                    rok, rtext = False, f"교정 오류: {e}"
                if rok:
                    text = rtext
                    used += " + 문맥교정"
                else:
                    used += " (문맥교정 실패 — 원문 사용)"
                    self.after(0, lambda m=rtext: self._stt_status_var.set(f"⚠️ 문맥 교정 실패, 원문 사용: {m[:50]}"))

            self._pipeline_stt_engine_used = used
            self.after(0, lambda: self._on_pipeline_stt_done(ok, text))

        threading.Thread(target=run_stt, daemon=True).start()

    def _on_pipeline_stt_done(self, ok: bool, text: str):
        """② STT 완료 콜백"""
        if not ok:
            self._processing = False
            self._btn_pipeline.config(state="normal")
            self._btn_cancel.config(state="disabled")
            self._stt_status_var.set(f"❌ STT 실패: {text[:60]}")
            messagebox.showerror("STT 오류", text)
            return

        self._stt_text = text
        self._stt_box.delete("1.0", "end")
        self._stt_box.insert("1.0", text)
        self._stt_status_var.set("✅ STT 변환 완료!")
        self._set_prog(self._stt_prog, 100)
        self._btn_resummarize.config(state="normal")

        if self._pipeline_rename_spk:
            self._show_speaker_rename_dialog(text)
        else:
            self._start_pipeline_summary(text)

    def _show_speaker_rename_dialog(self, stt_text: str):
        """③ 화자 이름 입력 다이얼로그"""
        found = sorted(set(re.findall(r'\[화자(\d+)\]', stt_text)), key=int)
        if not found:
            n = self._spk_var.get()
            found = [str(i) for i in range(1, max(n, 1) + 1)] if n > 0 else ["1", "2"]

        dlg = tk.Toplevel(self)
        dlg.title("화자 이름 입력")
        dlg.resizable(False, False)
        dlg.grab_set()
        dlg.focus_set()

        self.update_idletasks()
        x = self.winfo_x() + self.winfo_width() // 2 - 200
        y = self.winfo_y() + self.winfo_height() // 2 - 150
        dlg.geometry(f"400x{min(120 + len(found) * 44, 500)}+{x}+{y}")
        dlg.configure(bg=CARD_BG)

        tk.Label(dlg, text="화자 이름 입력",
                 font=FONT_H2, bg=CARD_BG, fg=TEXT).pack(pady=(14, 4))
        tk.Label(dlg, text="STT 결과에 표시될 이름을 입력하세요.",
                 font=FONT_SMALL, bg=CARD_BG, fg=TEXT_LIGHT).pack()
        ttk.Separator(dlg).pack(fill="x", padx=16, pady=6)

        entries = {}
        frm = tk.Frame(dlg, bg=CARD_BG)
        frm.pack(fill="x", padx=20)
        for num in found:
            row = tk.Frame(frm, bg=CARD_BG)
            row.pack(fill="x", pady=3)
            tk.Label(row, text=f"화자{num}:", font=FONT_BODY,
                     bg=CARD_BG, fg=TEXT, width=8, anchor="w").pack(side="left")
            e = tk.Entry(row, font=FONT_BODY, width=22)
            e.insert(0, f"화자{num}")
            e.pack(side="left", padx=4)
            entries[num] = e

        def _apply():
            speaker_names = {int(k): v.get().strip() for k, v in entries.items()}
            updated = gemini.apply_speaker_names(stt_text, speaker_names)
            self._stt_text = updated
            self._stt_box.delete("1.0", "end")
            self._stt_box.insert("1.0", updated)
            dlg.destroy()
            self._start_pipeline_summary(updated)

        def _skip():
            dlg.destroy()
            self._start_pipeline_summary(stt_text)

        btn_row = tk.Frame(dlg, bg=CARD_BG)
        btn_row.pack(pady=10)
        self._btn(btn_row, "✔ 적용", SUCCESS, _apply, w=10).pack(side="left", padx=6)
        self._btn(btn_row, "건너뛰기", TEXT_LIGHT, _skip, w=10).pack(side="left", padx=6)
        dlg.protocol("WM_DELETE_WINDOW", _skip)

    def _start_pipeline_summary(self, stt_text: str, dt_override: str = ""):
        """④ 요약 자동 시작"""
        if self._cancel_event.is_set():
            self._processing = False
            self._btn_pipeline.config(state="normal")
            self._btn_txt_import.config(state="normal")
            self._btn_cancel.config(state="disabled")
            self._sum_status_var.set("중단되었습니다.")
            return

        api_key = self._cfg.get("gemini_api_key", "")
        self._sum_prog["value"] = 0
        self._sum_status_var.set("요약 생성 중...")
        self._sum_box.delete("1.0", "end")

        # 커스텀 프롬프트 적용
        custom_inst = ""
        if self._cfg.get("custom_prompt_enabled") and self._cfg.get("custom_prompt_text"):
            custom_inst = self._cfg["custom_prompt_text"]
        custom_inst = chr(10).join(filter(None, [custom_inst, self._glossary_block(), self._attendee_block()]))

        prev_notes = self._get_obsidian_notes_content()

        # 녹음파일 생성시간으로 dt_override 결정 (미전달 시 MP3 생성시간 자동 사용)
        if not dt_override and self._current_mp3 and os.path.exists(self._current_mp3):
            try:
                ctime = os.path.getctime(self._current_mp3)
                dt_override = datetime.fromtimestamp(ctime).strftime("%Y년 %m월 %d일 %H:%M")
            except Exception:
                pass

        def run_sum():
            if self._pipeline_ai_engine == "claude":
                cl_key = self._cfg.get("claude_api_key", "")
                ok, text = claude.summarize(
                    stt_text, cl_key,
                    progress_cb=lambda v: self.after(0, lambda: self._set_prog(self._sum_prog, v)),
                    summary_mode=self._pipeline_sum_mode,
                    cancel_event=self._cancel_event,
                    custom_instruction=custom_inst,
                    dt_override=dt_override,
                )
            elif self._pipeline_ai_engine == "chatgpt":
                gpt_key = self._cfg.get("chatgpt_api_key", "")
                ok, text = self._summarize_with_chatgpt(
                    stt_text, gpt_key,
                    progress_cb=lambda v: self.after(0, lambda: self._set_prog(self._sum_prog, v)),
                    summary_mode=self._pipeline_sum_mode,
                    cancel_event=self._cancel_event,
                    custom_instruction=custom_inst,
                    dt_override=dt_override,
                )
            else:
                ok, text = gemini.summarize(
                    stt_text, api_key,
                    progress_cb=lambda v: self.after(0, lambda: self._set_prog(self._sum_prog, v)),
                    summary_mode=self._pipeline_sum_mode,
                    cancel_event=self._cancel_event,
                    custom_instruction=custom_inst,
                    company_name=self._pipeline_company_name,
                    prev_notes=prev_notes,
                    dt_override=dt_override,
                )
            self.after(0, lambda: self._on_pipeline_summary_done(ok, text, stt_text))

        threading.Thread(target=run_sum, daemon=True).start()

    def _on_pipeline_summary_done(self, ok: bool, text: str, stt_text: str):
        """④ 요약 완료 → ⑤ 파일명 입력 → ⑥ 로컬 저장"""
        self._processing = False
        self._set_sleep_prevention(False)   # 🔓 절전 방지 OFF (요약 완료)
        self._btn_pipeline.config(state="normal")
        self._btn_txt_import.config(state="normal")
        self._btn_cancel.config(state="disabled")

        if not ok:
            self._sum_status_var.set(f"❌ 요약 실패: {text[:60]}")
            messagebox.showerror("요약 오류", text)
            return

        # ★ v3.1.4: 회의록 끝에 STT 엔진 표기(폴백 반영)
        used = getattr(self, "_pipeline_stt_engine_used", "")
        if used:
            text = text.rstrip() + f"\n\n---\n*STT 엔진: {used}*"

        # 요약 결과 표시
        self._summary_text = text
        self._sum_box.delete("1.0", "end")
        self._sum_box.insert("1.0", text)
        self._sum_status_var.set("✅ 요약 완료!")
        self._set_prog(self._sum_prog, 100)

        # ⑤ 파일명 — 묻지 않는다. 미리 입력한 제목, 없으면 요약에서 뽑은 기본 이름
        save_name = self._unique_name(self._custom_title() or self._make_default_name(text))
        self._reset_title()        # 이번 제목이 다음 회의에 남지 않도록
        self._meta_used = True

        # ⑥ 로컬 저장
        msgs = []
        mp3_path = self._current_mp3
        stt_path = sum_path = None
        self._current_sum_path = None

        if stt_text:
            ok2, path = fm.save_stt_text(stt_text, str(config.STT_SAVE_DIR),
                                         save_name + "_STT")
            if ok2:
                stt_path = path
                msgs.append(f"✅ STT 저장: {Path(path).name}")
            else:
                msgs.append(f"❌ STT 저장 실패: {path}")

        if text:
            ok3, path = fm.save_summary_text(text, str(config.SUMMARY_SAVE_DIR),
                                             save_name + "_회의록")
            if ok3:
                sum_path = path
                self._current_sum_path = path
                msgs.append(f"✅ 요약 저장: {Path(path).name}")
            else:
                msgs.append(f"❌ 요약 저장 실패: {path}")

        # ⑦ Google Drive 업로드 (인증된 경우 + 자동 업로드 설정 ON)
        drive_mp3_link = drive_stt_link = drive_sum_link = ""
        drv_status = gdrive.get_credentials_status()
        auto_upload = self._cfg.get("drive_auto_upload", True)

        if drv_status["status"] == "authenticated" and auto_upload:
            self._save_status_var.set("☁ Google Drive 업로드 중...")
            self.update()

            mp3_fid = self._cfg.get("drive_mp3_folder_id", "")
            txt_fid = self._cfg.get("drive_txt_folder_id", "")

            if not mp3_fid or not txt_fid:
                # 폴더 ID 미설정 시 자동 생성 후 업로드
                mp3_name = self._cfg.get("drive_mp3_folder_name", "녹음파일")
                txt_name = self._cfg.get("drive_txt_folder_name", "회의록(요약)")
                r = gdrive.init_drive_folders(mp3_name, txt_name)
                if r["mp3_ok"]:
                    mp3_fid = r["mp3_id"]
                    self._cfg["drive_mp3_folder_id"] = mp3_fid
                if r["txt_ok"]:
                    txt_fid = r["txt_id"]
                    self._cfg["drive_txt_folder_id"] = txt_fid
                config.save_config(self._cfg)

            _mp3_fid_snap = mp3_fid
            _txt_fid_snap = txt_fid

            def run_drive_upload():
                results = gdrive.upload_meeting_files(
                    mp3_path or "", stt_path or "", sum_path or "",
                    mp3_folder_id=_mp3_fid_snap,
                    txt_folder_id=_txt_fid_snap)
                self.after(0, lambda: self._on_drive_upload_done(
                    results, mp3_path, stt_path, sum_path,
                    save_name, stt_text, text, msgs))

            threading.Thread(target=run_drive_upload, daemon=True).start()
            return   # Drive 업로드 완료 후 콜백에서 DB 저장 및 팝업 표시

        # Drive 미연결 또는 자동 업로드 OFF → 바로 DB 저장
        if drv_status["status"] != "authenticated":
            msgs.append("☁ Drive 미연결 (로컬 저장만 완료)")
        elif not auto_upload:
            msgs.append("☁ Drive 자동 업로드 OFF")

        self._finalize_save(mp3_path, stt_path, sum_path, save_name,
                            stt_text, text, msgs,
                            drive_mp3_link, drive_stt_link, drive_sum_link)

    def _on_drive_upload_done(self, results: dict, mp3_path, stt_path, sum_path,
                               save_name, stt_text, text, msgs: list):
        """Drive 업로드 완료 콜백"""
        drive_mp3_link = drive_stt_link = drive_sum_link = ""

        label_map = {"mp3": "MP3", "stt": "STT", "summary": "요약"}
        for key, lbl in label_map.items():
            r = results.get(key, {})
            if r.get("ok"):
                if key == "mp3":
                    drive_mp3_link = r["link"]
                elif key == "stt":
                    drive_stt_link = r["link"]
                else:
                    drive_sum_link = r["link"]
                msgs.append(f"☁ {lbl} Drive 업로드 완료")
            elif r.get("msg") and r["msg"] != "파일 없음":
                msgs.append(f"❌ {lbl} Drive 실패: {r['msg']}")

        self._finalize_save(mp3_path, stt_path, sum_path, save_name,
                            stt_text, text, msgs,
                            drive_mp3_link, drive_stt_link, drive_sum_link)

    def _finalize_save(self, mp3_path, stt_path, sum_path, save_name,
                       stt_text, text, msgs,
                       drive_mp3_link, drive_stt_link, drive_sum_link):
        """DB 저장 + Obsidian 저장 + 완료 팝업"""
        # DB 저장
        if mp3_path or stt_path or sum_path:
            mid = database.save_meeting(
                file_name=save_name,
                mp3_local_path=mp3_path or "",
                stt_local_path=stt_path or "",
                summary_local_path=sum_path or "",
                stt_text=stt_text,
                summary_text=text,
                drive_mp3_link=drive_mp3_link,
                drive_stt_link=drive_stt_link,
                drive_summary_link=drive_sum_link,
                file_size_mb=fm.get_file_size_mb(mp3_path) if mp3_path else 0,
            )
            self._meeting_id = mid
            msgs.append(f"✅ DB 저장 완료 (ID: {mid})")
        self._refresh_list()

        # Obsidian 노트 자동 생성 (confirm=False: 다이얼로그 없이 바로 저장)
        if text and self._cfg.get("obsidian_auto_save", True):
            obs_result = self._save_obsidian_note(text, save_name, confirm=False)
            msgs.append(obs_result)

        # 저장 상태 표시
        self._save_status_var.set(" | ".join(msgs))

        # 완료 팝업
        result_lines = ["🎉 처리 완료!", ""]
        result_lines += msgs
        result_lines += ["", f"📁 저장 위치: {config.RECORDING_BASE}"]
        if drive_mp3_link or drive_stt_link or drive_sum_link:
            result_lines += ["", "☁ Google Drive 링크:", drive_mp3_link or ""]
        messagebox.showinfo("완료", "\n".join(result_lines))

    def _extract_counterpart_name(self, summary_text: str) -> str:
        """회의록 본문 헤더 테이블에서 상대방/기업명을 자동 추출"""
        import re as _re
        mode = self._pipeline_sum_mode

        # 모드별 추출 대상 필드 (마크다운 테이블 행 패턴)
        # 형식: | 필드명 | 값 |
        field_patterns = {
            "topic": [
                r'\|\s*참\s*석\s*기\s*관\s*\|\s*(.+?)\s*\|',
                r'\|\s*회의명\s*/\s*안건\s*\|\s*(.+?)\s*\|',
            ],
            "flow": [
                r'\|\s*참\s*석\s*자\s*\|\s*(.+?)\s*\|',
            ],
            "phone": [
                r'\|\s*상\s*대\s*방\s*\|\s*(.+?)\s*\|',
            ],
        }

        patterns = field_patterns.get(mode, [])
        for pattern in patterns:
            m = _re.search(pattern, summary_text)
            if m:
                raw = m.group(1).strip()
                # 빈값·AI자동식별·괄호 플레이스홀더 필터
                if raw and raw not in ("(참석 기관 및 인원 자동 식별)", "(투자업체명 자동 식별)",
                                       "[참석자]", "AI 자동 생성", "") \
                        and not raw.startswith("("):
                    # 첫 번째 항목만 사용 (여러 기관이면 첫 기관명)
                    first = _re.split(r'[/,·\n]', raw)[0].strip()
                    # 대괄호 제거
                    first = _re.sub(r'[\[\]]', '', first).strip()
                    if first:
                        return first
        return ""

    def _make_default_name(self, summary_text: str = "", mode: str = None) -> str:
        """기본 파일명 생성: {제목}_YYYYMMDD_모드명
        제목은 요약 본문에서 자동 추출. 추출 불가 시 날짜만 사용."""
        mode_label_map = {
            "topic":       "회의록",
            "formal_md":   "업무미팅",
            "ir_md":       "IR미팅",
            "flow":        "티타임",
            "phone":       "전화통화메모",
            "lecture_md":  "강의요약",
            "speaker":     "주간회의",
            "conference":  "컨퍼런스",
            "org":         "단체회의",
            "homily":      "강론",
        }
        _mode = mode or self._pipeline_sum_mode
        mode_label = mode_label_map.get(_mode, _mode)
        date_str = datetime.now().strftime("%Y%m%d")

        title = ""
        if summary_text:
            # 임시로 mode 교체 후 추출
            _prev = self._pipeline_sum_mode
            if _mode != _prev:
                self._pipeline_sum_mode = _mode
            title = self._extract_counterpart_name(summary_text)
            if _mode != _prev:
                self._pipeline_sum_mode = _prev

        if title:
            return f"{title}_{date_str}_{mode_label}"
        return f"{date_str}_{mode_label}"

    def _save_obsidian_note(self, summary_text: str, save_name: str,
                            mode: str = None, confirm: bool = True) -> str:
        """Obsidian 회의록 노트 자동 생성 (저장 전 파일명 확인 다이얼로그 포함)

        파일명 형식 — 로컬 저장명과 동일:
          {회사명}_YYYYMMDD_모드명
          예) 서메어_20260504_IR미팅, 테라릭스_20260504_업무미팅, 20260504_주간회의
        """
        try:
            _OBSIDIAN_DEFAULT = r"C:\Users\anton\Documents\Obsidian_KRUN_Antonio\08_회의록"
            obsidian_dir = (self._cfg.get("obsidian_meeting_dir") or "").strip() or _OBSIDIAN_DEFAULT
            mode = mode or self._pipeline_sum_mode

            # 로컬 저장명과 동일하게 사용 (save_name이 이미 _make_default_name으로 생성된 값)
            note_title = save_name

            # 파일명 확인 (confirm=True 시 다이얼로그, False 시 자동 저장)
            if confirm:
                confirmed_title = simpledialog.askstring(
                    "Obsidian 저장 — 파일명 확인",
                    "저장할 파일명을 확인하거나 수정하세요.\n(.md 확장자 자동 추가)",
                    initialvalue=note_title,
                    parent=self,
                )
                if not confirmed_title or not confirmed_title.strip():
                    return "📓 Obsidian 저장 취소됨"
                confirmed_title = confirmed_title.strip()
            else:
                confirmed_title = note_title
            # 파일명에 사용 불가한 문자 제거
            confirmed_title = re.sub(r'[\\/:*?"<>|]', '_', confirmed_title)

            note_filename = confirmed_title + ".md"
            note_path = os.path.join(obsidian_dir, note_filename)

            # 디렉토리 생성 (없을 경우)
            os.makedirs(obsidian_dir, exist_ok=True)

            with open(note_path, "w", encoding="utf-8") as f:
                f.write(summary_text)

            return f"📓 Obsidian 저장: {note_filename}"
        except Exception as e:
            return f"⚠ Obsidian 저장 실패: {e}"

    def _resummarize(self):
        """🔄 커스텀 재요약 — 녹음/변환 탭의 커스텀 프롬프트를 현재 STT 텍스트에 적용"""
        if not self._stt_text:
            messagebox.showwarning("알림", "STT 변환 결과가 없습니다. 먼저 변환을 실행해주세요.")
            return
        api_key = self._cfg.get("gemini_api_key", "")
        if not api_key:
            messagebox.showwarning("알림", "설정 탭에서 Gemini API 키를 입력해주세요.")
            return
        if self._processing:
            messagebox.showwarning("알림", "이미 처리 중입니다. 완료 후 실행해주세요.")
            return
        custom_text = self._cfg.get("custom_prompt_text", "")
        if not custom_text.strip():
            messagebox.showwarning("알림",
                "STT 변환 아래의 🎯 요약 커스텀 프롬프트에 지시사항을 입력해주세요.")
            return

        custom_text = chr(10).join(filter(None, [custom_text, self._glossary_block(), self._attendee_block()]))
        self._processing = True
        self._cancel_event.clear()
        self._btn_pipeline.config(state="disabled")
        self._btn_resummarize.config(state="disabled")
        self._btn_cancel.config(state="normal")
        self._sum_prog["value"] = 0
        self._sum_status_var.set("커스텀 재요약 중...")
        self._sum_box.delete("1.0", "end")

        prev_notes = self._get_obsidian_notes_content()

        # 현재 MP3 파일 생성시간으로 dt_override 결정
        _rs_dt = ""
        if self._current_mp3 and os.path.exists(self._current_mp3):
            try:
                _rs_dt = datetime.fromtimestamp(
                    os.path.getctime(self._current_mp3)
                ).strftime("%Y년 %m월 %d일 %H:%M")
            except Exception:
                pass

        def run():
            if self._pipeline_ai_engine == "claude":
                cl_key = self._cfg.get("claude_api_key", "")
                ok, text = claude.summarize(
                    self._stt_text, cl_key,
                    progress_cb=lambda v: self.after(0, lambda: self._set_prog(self._sum_prog, v)),
                    summary_mode=self._pipeline_sum_mode,
                    cancel_event=self._cancel_event,
                    custom_instruction=custom_text,
                    dt_override=_rs_dt,
                )
            elif self._pipeline_ai_engine == "chatgpt":
                gpt_key = self._cfg.get("chatgpt_api_key", "")
                ok, text = self._summarize_with_chatgpt(
                    self._stt_text, gpt_key,
                    progress_cb=lambda v: self.after(0, lambda: self._set_prog(self._sum_prog, v)),
                    summary_mode=self._pipeline_sum_mode,
                    cancel_event=self._cancel_event,
                    custom_instruction=custom_text,
                    dt_override=_rs_dt,
                )
            else:
                ok, text = gemini.summarize(
                    self._stt_text, api_key,
                    progress_cb=lambda v: self.after(0, lambda: self._set_prog(self._sum_prog, v)),
                    summary_mode=self._pipeline_sum_mode,
                    cancel_event=self._cancel_event,
                    custom_instruction=custom_text,
                    company_name=self._pipeline_company_name,
                    prev_notes=prev_notes,
                    dt_override=_rs_dt,
                )
            self.after(0, lambda: self._on_resummarize_done(ok, text))

        threading.Thread(target=run, daemon=True).start()

    def _on_resummarize_done(self, ok: bool, text: str):
        """커스텀 재요약 완료 콜백 → 로컬/Drive 저장"""
        self._processing = False
        self._btn_pipeline.config(state="normal")
        self._btn_resummarize.config(state="normal")
        self._btn_cancel.config(state="disabled")

        if not ok:
            self._sum_status_var.set(f"❌ 재요약 실패: {text[:60]}")
            messagebox.showerror("재요약 오류", text)
            return

        self._summary_text = text
        self._sum_box.delete("1.0", "end")
        self._sum_box.insert("1.0", text)
        self._sum_status_var.set("✅ 커스텀 재요약 완료!")
        self._set_prog(self._sum_prog, 100)

        # ── 파일명 (묻지 않음) ───────────────────────────
        save_name = self._unique_name(self._custom_title() or self._make_default_name(text))
        self._reset_title()

        # ── 로컬 저장 ────────────────────────────────────
        msgs = []
        sum_path = None
        self._current_sum_path = None

        ok3, path = fm.save_summary_text(text, str(config.SUMMARY_SAVE_DIR),
                                         save_name + "_재요약")
        if ok3:
            sum_path = path
            self._current_sum_path = path
            msgs.append(f"✅ 재요약 저장: {Path(path).name}")
        else:
            msgs.append(f"❌ 재요약 저장 실패: {path}")

        # ── Google Drive 업로드 ──────────────────────────
        drive_sum_link = ""
        drv_status = gdrive.get_credentials_status()
        auto_upload = self._cfg.get("drive_auto_upload", True)

        if drv_status["status"] == "authenticated" and auto_upload:
            self._save_status_var.set("☁ Google Drive 업로드 중...")
            self.update()
            folder_name = self._cfg.get("drive_folder_name", "회의녹음요약")

            def run_drive():
                results = gdrive.upload_meeting_files(
                    "", "", sum_path or "", folder_name)
                self.after(0, lambda: self._on_resummarize_drive_done(
                    results, sum_path, save_name, text, msgs))

            threading.Thread(target=run_drive, daemon=True).start()
            return  # Drive 완료 콜백에서 마무리

        # Drive 미연결
        if drv_status["status"] != "authenticated":
            msgs.append("☁ Drive 미연결 (로컬 저장만 완료)")
        elif not auto_upload:
            msgs.append("☁ Drive 자동 업로드 OFF")

        self._finalize_resummarize(sum_path, save_name, text, msgs, "")

    def _on_resummarize_drive_done(self, results, sum_path, save_name, text, msgs):
        """커스텀 재요약 Drive 업로드 완료 콜백"""
        drive_sum_link = ""
        if results.get("summary", {}).get("ok"):
            drive_sum_link = results["summary"]["link"]
            msgs.append("☁ 요약 Drive 업로드 완료")
        elif "summary" in results:
            msgs.append(f"❌ 요약 Drive 실패: {results['summary']['msg'][:40]}")
        self._finalize_resummarize(sum_path, save_name, text, msgs, drive_sum_link)

    def _finalize_resummarize(self, sum_path, save_name, text, msgs, drive_sum_link):
        """커스텀 재요약 DB 저장 + 완료 팝업"""
        # DB: 기존 레코드가 있으면 요약 업데이트, 없으면 새 레코드
        if self._meeting_id:
            database.update_meeting_summary(
                self._meeting_id,
                summary_text=text,
                summary_local_path=sum_path or "",
            )
            msgs.append(f"✅ DB 업데이트 (ID: {self._meeting_id})")
        elif sum_path:
            mid = database.save_meeting(
                file_name=save_name,
                mp3_local_path="",
                stt_local_path="",
                summary_local_path=sum_path,
                stt_text=self._stt_text,
                summary_text=text,
                drive_mp3_link="",
                drive_stt_link="",
                drive_summary_link=drive_sum_link,
                file_size_mb=0,
            )
            self._meeting_id = mid
            msgs.append(f"✅ DB 저장 (ID: {mid})")

        self._refresh_list()
        self._save_status_var.set(" | ".join(msgs))

        result_lines = ["🎉 커스텀 재요약 저장 완료!", ""] + msgs
        result_lines += ["", f"📁 저장 위치: {config.SUMMARY_SAVE_DIR}"]
        if drive_sum_link:
            result_lines += ["", f"☁ Drive 링크: {drive_sum_link}"]
        messagebox.showinfo("완료", "\n".join(result_lines))

    def _summarize_with_chatgpt(self, stt_text: str, api_key: str,
                                 progress_cb=None, summary_mode: str = "speaker",
                                 cancel_event=None, custom_instruction: str = "",
                                 dt_override: str = "") -> tuple:
        """ChatGPT (OpenAI) 요약 — claude_service 패턴 준용"""
        if not api_key:
            return False, "ChatGPT API 키가 없습니다. 설정 탭에서 입력해주세요."
        if not stt_text.strip():
            return False, "변환된 텍스트가 비어 있습니다."
        try:
            import openai
        except ImportError:
            return False, "openai 패키지가 설치되지 않았습니다.\n'pip install openai' 실행 후 재시도해주세요."

        # gemini_service 템플릿 재사용
        from claude_service import _get_template
        template, trim_fn = _get_template(summary_mode)
        template, focus_suffix = gemini.apply_focus_person(template, summary_mode, self._cfg)
        try:
            if progress_cb: progress_cb(10)
            if cancel_event and cancel_event.is_set():
                return False, "사용자에 의해 중단되었습니다."

            from datetime import datetime as _dt
            _dt_str = dt_override if dt_override else _dt.now().strftime("%Y년 %m월 %d일 %H:%M")
            prompt = template.format(
                text=stt_text[:300000],
                dt=_dt_str,
            )
            if custom_instruction and custom_instruction.strip():
                prompt += f"\n\n[추가 지시사항]\n{custom_instruction.strip()}"
            prompt += focus_suffix

            if progress_cb: progress_cb(30)

            client = openai.OpenAI(api_key=api_key)
            resp = client.chat.completions.create(
                model=config.CHATGPT_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=8192,
                temperature=0.3,
            )
            if cancel_event and cancel_event.is_set():
                return False, "사용자에 의해 중단되었습니다."
            if progress_cb: progress_cb(100)
            result = resp.choices[0].message.content or ""
            if not result:
                return False, "ChatGPT 응답이 비어 있습니다."
            return True, trim_fn(result)
        except Exception as e:
            return False, f"ChatGPT 오류: {str(e)[:300]}"

    # ── 절전 방지 ─────────────────────────────────────────
    def _set_sleep_prevention(self, active: bool):
        """Windows 절전 방지 ON/OFF (녹음·STT·요약 처리 중 PC 절전 차단)"""
        if not self._kernel32:
            return
        try:
            if active:
                self._kernel32.SetThreadExecutionState(
                    self._ES_CONTINUOUS | self._ES_SYSTEM_REQUIRED
                )
                self._sleep_prevention_active = True
            else:
                self._kernel32.SetThreadExecutionState(self._ES_CONTINUOUS)
                self._sleep_prevention_active = False
        except Exception:
            pass

    def _cancel_process(self):
        """■ 중단 버튼"""
        self._cancel_event.set()
        self._stt_status_var.set("중단 요청됨...")
        self._sum_status_var.set("중단 요청됨...")
        self._set_sleep_prevention(False)

    # ════════════════════════════════════════════════════
    # 회의 목록
    # ════════════════════════════════════════════════════
    def _refresh_list(self):
        self._tree.delete(*self._tree.get_children())
        for m in database.get_all_meetings():
            has_drive = bool(
                m.get("drive_mp3_link") or
                m.get("drive_stt_link") or
                m.get("drive_summary_link"))
            self._tree.insert("", "end", iid=str(m["id"]), values=(
                m.get("created_at", "")[:16],
                m.get("file_name", ""),
                "✅" if m.get("mp3_local_path") else "❌",
                "✅" if m.get("stt_text") else "❌",
                "✅" if m.get("summary_text") else "❌",
                "☁✅" if has_drive else "—",
            ))

    def _on_list_select(self, event):
        """트리뷰 선택 시 요약/STT 분리 뷰 자동 표시"""
        sel = self._tree.selection()
        if not sel:
            return
        mid  = int(sel[0])
        data = database.get_meeting(mid)
        self._selected_meeting_data = data

        # 녹음파일 바로 청취
        self._list_player.load(data.get("mp3_local_path"))

        # 요약 탭
        self._sum_detail_box.delete("1.0", "end")
        self._sum_detail_box.insert("1.0", data.get("summary_text", "(요약 없음)"))

        # STT 원문 탭
        self._stt_detail_box.delete("1.0", "end")
        self._stt_detail_box.insert("1.0", data.get("stt_text", "(STT 원문 없음)"))

    def _save_selected_to_obsidian(self):
        """📓 Obsidian 저장 — 회의목록에서 선택한 항목을 Obsidian 볼트에 저장"""
        sel = self._tree.selection()
        if not sel:
            messagebox.showwarning("알림", "목록에서 항목을 선택해주세요.")
            return

        data = self._selected_meeting_data
        summary_text = data.get("summary_text", "")
        if not summary_text or summary_text == "(요약 없음)":
            messagebox.showwarning("알림", "선택한 항목에 저장된 회의록 요약이 없습니다.")
            return

        file_name = data.get("file_name", "")
        # 파일명에서 요약 모드 추정 (summary_mode 필드 있으면 우선 사용)
        stored_mode = data.get("summary_mode", "")
        mode_label_to_key = {
            "회의록": "topic",
            "강의요약": "lecture_md", "네트워킹(티타임)": "flow",
            "전화통화메모": "phone", "강론": "homily",
        }
        inferred_mode = mode_label_to_key.get(stored_mode, self._pipeline_sum_mode)

        result = self._save_obsidian_note(summary_text, file_name, mode=inferred_mode)
        messagebox.showinfo("Obsidian 저장", result)

    # ── 🔬 정밀 재변환 (v4.1.0) ─────────────────────────
    _PRECISE_MODES = [
        ("topic", "다자간협의"), ("formal_md", "업무미팅"), ("ir_md", "IR미팅"),
        ("flow", "티타임"), ("phone", "전화통화메모"), ("lecture_md", "강의요약"),
        ("speaker", "주간회의"), ("conference", "컨퍼런스"), ("org", "단체회의"), ("homily", "강론"),
    ]

    def _guess_mode_from_name(self, file_name: str) -> str:
        """파일명의 모드 라벨(예: _티타임, _단체회의)로 원래 양식 추정"""
        name = file_name or ""
        for key, label in self._PRECISE_MODES:
            if label in name:
                return key
        for label, key in (("네트워킹", "flow"), ("업무", "formal_md"), ("회의록", "topic")):
            if label in name:
                return key
        return self._pipeline_sum_mode

    def _precise_redo_dialog(self):
        """🔬 정밀 재변환 — 선택한 회의를 ①정밀 STT ②문맥 교정 ③정밀 요약으로 다시 처리.
        기존 파일은 덮어쓰지 않고 _정밀STT / _정밀요약 으로 새로 저장."""
        sel = self._tree.selection()
        if not sel:
            messagebox.showwarning("알림", "목록에서 다시 처리할 회의를 선택해주세요.")
            return
        if self._processing:
            messagebox.showwarning("알림", "이미 처리 중입니다. 완료 후 실행해주세요.")
            return
        if not self._cfg.get("gemini_api_key", ""):
            messagebox.showwarning("알림", "정밀 재변환은 Gemini를 사용합니다. 설정 탭에서 Gemini API 키를 입력해주세요.")
            return

        data = dict(database.get_meeting(int(sel[0])) or {})
        mp3 = data.get("mp3_local_path") or ""
        has_audio = bool(mp3) and os.path.exists(mp3)
        has_stt = bool((data.get("stt_text") or "").strip())
        if not has_audio and not has_stt:
            messagebox.showwarning("알림", "이 회의에는 음성 파일도 STT 원문도 없어 다시 처리할 수 없습니다.")
            return

        dlg = tk.Toplevel(self)
        dlg.title("🔬 정밀 재변환")
        dlg.geometry("620x560")
        dlg.transient(self)
        dlg.grab_set()
        pad = {"padx": 16, "pady": (8, 0)}

        tk.Label(dlg, text=f"대상: {data.get('file_name', '')}",
                 font=FONT_BODY, anchor="w").pack(fill="x", **pad)
        tk.Label(dlg, text=("🎙 음성 파일 있음 — 음성부터 다시 변환할 수 있습니다." if has_audio
                            else "⚠ 음성 파일이 없어 기존 STT 원문을 교정합니다."),
                 font=FONT_SMALL, fg=TEXT_LIGHT, anchor="w").pack(fill="x", padx=16)

        tk.Label(dlg, text="참고 문맥 — 참석자 이름·직함, 회사/단체명, 전문용어, 회의 배경 (정확도에 가장 큰 영향)",
                 font=FONT_SMALL, anchor="w", wraplength=580, justify="left").pack(fill="x", **pad)
        ctx_box = scrolledtext.ScrolledText(dlg, height=9, font=FONT_BODY, wrap="word")
        ctx_box.pack(fill="both", expand=True, padx=16, pady=(4, 0))
        ctx_box.insert("1.0", f"회의: {data.get('file_name', '')}\n참석자: \n용어: ")

        opt = tk.Frame(dlg)
        opt.pack(fill="x", **pad)
        v_audio = tk.BooleanVar(value=has_audio)
        tk.Checkbutton(opt, text="① 음성으로 다시 변환 (5분 구간 + 참고 문맥)",
                       variable=v_audio, state=("normal" if has_audio else "disabled"),
                       fg="black").pack(anchor="w")
        v_refine = tk.BooleanVar(value=True)
        tk.Checkbutton(opt, text="② 문맥으로 오인식 교정", variable=v_refine,
                       fg="black").pack(anchor="w")
        tk.Label(opt, text="③ 정밀 요약은 항상 실행 (불명확 표기 + 확인 필요 목록)",
                 font=FONT_SMALL, fg=TEXT_LIGHT).pack(anchor="w")

        mode_row = tk.Frame(dlg)
        mode_row.pack(fill="x", **pad)
        tk.Label(mode_row, text="요약 양식:", font=FONT_BODY).pack(side="left")
        mode_map = dict(self._PRECISE_MODES)
        v_mode = tk.StringVar(value=mode_map.get(
            self._guess_mode_from_name(data.get("file_name", "")), "다자간협의"))
        ttk.Combobox(mode_row, textvariable=v_mode, values=list(mode_map.values()),
                     state="readonly", width=16).pack(side="left", padx=8)

        def start():
            mode_key = {lbl: k for k, lbl in self._PRECISE_MODES}[v_mode.get()]
            context = ctx_box.get("1.0", "end").strip()
            use_audio = bool(v_audio.get()) and has_audio
            do_refine = bool(v_refine.get())
            dlg.destroy()
            self._run_precise_redo(data, context, use_audio, do_refine, mode_key)

        btns = tk.Frame(dlg)
        btns.pack(fill="x", padx=16, pady=12)
        self._btn(btns, "▶ 실행", SUCCESS, start, w=10).pack(side="right", padx=4)
        self._btn(btns, "취소", DANGER, dlg.destroy, w=8).pack(side="right", padx=4)

    def _run_precise_redo(self, data, context, use_audio, do_refine, mode_key):
        """워커 스레드에서 3단계 실행. tkinter 접근은 메인 스레드 폴링으로만 (v4.0.5 교훈)."""
        import queue
        api_key = self._cfg.get("gemini_api_key", "")
        q = queue.Queue()
        self._processing = True
        self._cancel_event.clear()

        prog = tk.Toplevel(self)
        prog.title("🔬 정밀 재변환 진행 중")
        prog.geometry("480x150")
        prog.transient(self)
        status_var = tk.StringVar(value="준비 중...")
        tk.Label(prog, textvariable=status_var, font=FONT_BODY,
                 wraplength=440, justify="left").pack(fill="x", padx=16, pady=(16, 8))
        bar = ttk.Progressbar(prog, maximum=100)
        bar.pack(fill="x", padx=16)
        self._btn(prog, "중단", DANGER, self._cancel_event.set, w=8).pack(pady=10)
        prog.protocol("WM_DELETE_WINDOW", self._cancel_event.set)

        # 진행률 구간 배분 (없는 단계는 빼고 비율 재계산)
        stages = (["stt"] if use_audio else []) + (["refine"] if do_refine else []) + ["sum"]
        weights = {"stt": 60, "refine": 25, "sum": 15}
        total_w = sum(weights[s] for s in stages)

        def stage_range(name):
            a = sum(weights[s] for s in stages[:stages.index(name)]) * 100 // total_w
            return a, a + weights[name] * 100 // total_w

        dt_override = ""
        try:
            mp3 = data.get("mp3_local_path") or ""
            if mp3 and os.path.exists(mp3):
                dt_override = datetime.fromtimestamp(
                    os.path.getctime(mp3)).strftime("%Y년 %m월 %d일 %H:%M")
            elif data.get("created_at"):
                dt_override = datetime.strptime(
                    data["created_at"][:16], "%Y-%m-%d %H:%M").strftime("%Y년 %m월 %d일 %H:%M")
        except Exception:
            pass

        def run():
            def st(msg): q.put(("status", msg))
            def pg(name):
                a, b = stage_range(name)
                return lambda v: q.put(("prog", a + (b - a) * v // 100))
            steps = []
            stt_text = data.get("stt_text") or ""
            if use_audio:
                ok, res = gemini.precise_transcribe(
                    data["mp3_local_path"], api_key, context,
                    progress_cb=pg("stt"), status_cb=st, cancel_event=self._cancel_event)
                if not ok:
                    q.put(("fail", f"① 정밀 STT 실패: {res}")); return
                stt_text = res
                steps.append("정밀 STT")
            if do_refine:
                ok, res = gemini.refine_transcript(
                    stt_text, api_key, context, progress_cb=pg("refine"),
                    status_cb=st, cancel_event=self._cancel_event)
                if not ok:
                    q.put(("fail", f"② 문맥 교정 실패: {res}")); return
                stt_text = res
                steps.append("문맥 교정")
            st("③ 정밀 요약 작성 중...")
            ok, summary = gemini.summarize(
                stt_text, api_key, progress_cb=pg("sum"), summary_mode=mode_key,
                cancel_event=self._cancel_event,
                custom_instruction=gemini.precise_summary_instruction(context),
                dt_override=dt_override)
            if not ok:
                q.put(("fail", f"③ 정밀 요약 실패: {summary}")); return
            steps.append("정밀 요약")
            summary = summary.rstrip() + (
                f"\n\n*🔬 정밀 재변환: {' → '.join(steps)} (Gemini) · "
                f"{datetime.now().strftime('%Y-%m-%d')}*")
            q.put(("done", (stt_text, summary)))

        def poll():
            try:
                while True:
                    kind, val = q.get_nowait()
                    if kind == "status":
                        status_var.set(val)
                    elif kind == "prog":
                        bar["value"] = val
                    else:
                        self._processing = False
                        prog.destroy()
                        if kind == "fail":
                            messagebox.showerror("정밀 재변환 실패", val)
                        else:
                            self._finish_precise_redo(data, *val)
                        return
            except queue.Empty:
                pass
            self.after(200, poll)

        threading.Thread(target=run, daemon=True).start()
        self.after(200, poll)

    def _finish_precise_redo(self, data, stt_text, summary):
        """결과 저장 — 기존 파일 보존, _정밀STT/_정밀요약 새 파일 + DB 갱신"""
        base = re.sub(r"_(회의록|STT)$", "", (data.get("file_name") or "회의").strip())
        msgs = []
        ok1, p1 = fm.save_stt_text(stt_text, str(config.STT_SAVE_DIR), base + "_정밀STT")
        msgs.append(f"{'✅' if ok1 else '❌'} STT 저장: {Path(p1).name if ok1 else p1}")
        ok2, p2 = fm.save_summary_text(summary, str(config.SUMMARY_SAVE_DIR), base + "_정밀요약")
        msgs.append(f"{'✅' if ok2 else '❌'} 요약 저장: {Path(p2).name if ok2 else p2}")
        mid = data.get("id")
        if mid:
            database.update_meeting_summary(
                mid, stt_text=stt_text, summary_text=summary,
                summary_local_path=(p2 if ok2 else None))
            msgs.append(f"✅ 목록 갱신 (ID: {mid}) — 기존 파일은 그대로 보존")
        self._refresh_list()
        if mid and self._tree.exists(str(mid)):
            self._tree.selection_set(str(mid))
            self._tree.see(str(mid))
        self._detail_nb.select(0)
        messagebox.showinfo(
            "🔬 정밀 재변환 완료",
            "\n".join(msgs + ["", "Obsidian 저장이 필요하면 목록에서 📓 Obsidian 을 눌러주세요."]))

    # ── 마크다운 렌더러 (tkinter Text 태그 기반) ─────────
    def _render_md(self, widget, md_text: str):
        """마크다운 텍스트를 tkinter Text 위젯에 태그 스타일로 렌더링."""
        import re as _re

        _FONT_H1   = ("맑은 고딕", 17, "bold")
        _FONT_H2   = ("맑은 고딕", 14, "bold")
        _FONT_H3   = ("맑은 고딕", 12, "bold")
        _FONT_BOLD = ("맑은 고딕", 11, "bold")
        _FONT_ITAL = ("맑은 고딕", 11, "italic")
        _FONT_CODE = ("Consolas", 10)
        _FONT_BODY = ("맑은 고딕", 11)

        widget.tag_configure("h1",   font=_FONT_H1,  spacing1=8,  spacing3=6,  foreground="#1A1A2E")
        widget.tag_configure("h2",   font=_FONT_H2,  spacing1=6,  spacing3=4,  foreground="#16213E")
        widget.tag_configure("h3",   font=_FONT_H3,  spacing1=4,  spacing3=2,  foreground="#0F3460")
        widget.tag_configure("bold", font=_FONT_BOLD)
        widget.tag_configure("ital", font=_FONT_ITAL)
        widget.tag_configure("code", font=_FONT_CODE, background="#F0F0F0",
                              relief="flat", borderwidth=1)
        widget.tag_configure("bq",   font=_FONT_BODY, lmargin1=24, lmargin2=24,
                              foreground="#555555", background="#F6F6F6", spacing1=1)
        widget.tag_configure("hr",   font=("맑은 고딕", 2), background="#BBBBBB",
                              spacing1=6, spacing3=6)
        widget.tag_configure("tbl",  font=_FONT_CODE, background="#FAFAFA", lmargin1=8)
        widget.tag_configure("li",   font=_FONT_BODY, lmargin1=16, lmargin2=28)
        widget.tag_configure("body", font=_FONT_BODY)

        def _inline(text, base="body"):
            """인라인 bold / italic / code 처리 후 위젯에 삽입."""
            segments = _re.split(
                r'(\*\*\*[^*\n]+\*\*\*|\*\*[^*\n]+\*\*|__[^_\n]+__|'
                r'\*[^*\n]+\*|_[^_\n]+_|`[^`\n]+`)', text)
            for seg in segments:
                if _re.fullmatch(r'\*\*\*[^*\n]+\*\*\*', seg):
                    widget.insert("end", seg[3:-3], (base, "bold", "ital"))
                elif _re.fullmatch(r'\*\*[^*\n]+\*\*|__[^_\n]+__', seg):
                    inner = seg[2:-2]
                    widget.insert("end", inner, (base, "bold"))
                elif _re.fullmatch(r'\*[^*\n]+\*|_[^_\n]+_', seg):
                    inner = seg[1:-1]
                    widget.insert("end", inner, (base, "ital"))
                elif _re.fullmatch(r'`[^`\n]+`', seg):
                    widget.insert("end", seg[1:-1], "code")
                else:
                    widget.insert("end", seg, base)

        def _strip_md_bold(s):
            return _re.sub(r'\*\*([^*]+)\*\*', r'\1', s)

        lines = md_text.split("\n")
        i = 0
        while i < len(lines):
            line = lines[i]

            # 수평선
            if _re.match(r'^-{3,}$|^\*{3,}$|^_{3,}$', line.strip()):
                widget.insert("end", "─" * 72 + "\n", "hr")

            # H1
            elif _re.match(r'^# ', line):
                widget.insert("end", _strip_md_bold(line[2:].strip()) + "\n", "h1")

            # H2
            elif _re.match(r'^## ', line):
                widget.insert("end", _strip_md_bold(line[3:].strip()) + "\n", "h2")

            # H3
            elif _re.match(r'^### ', line):
                widget.insert("end", _strip_md_bold(line[4:].strip()) + "\n", "h3")

            # Blockquote
            elif line.startswith(">"):
                inner = _re.sub(r'^>+\s?', '', line)
                widget.insert("end", "  ▌ ", "bq")
                _inline(inner, "bq")
                widget.insert("end", "\n", "bq")

            # 테이블 구분선 (|---|---| 스타일) — 시각 구분선으로 대체
            elif _re.match(r'^\|[\s\-:]+\|', line):
                widget.insert("end", "  " + "─" * 64 + "\n", "tbl")

            # 테이블 행
            elif line.startswith("|"):
                widget.insert("end", line + "\n", "tbl")

            # 순서 없는 목록
            elif _re.match(r'^[\-\*\+]\s', line):
                body = line[2:].strip()
                widget.insert("end", "  • ", "li")
                _inline(body, "li")
                widget.insert("end", "\n", "li")

            # 순서 있는 목록
            elif _re.match(r'^\d+\.\s', line):
                m = _re.match(r'^(\d+\.)\s(.*)', line)
                if m:
                    widget.insert("end", f"  {m.group(1)} ", "li")
                    _inline(m.group(2), "li")
                    widget.insert("end", "\n", "li")

            # 빈 줄
            elif line.strip() == "":
                widget.insert("end", "\n", "body")

            # 일반 본문
            else:
                _inline(line, "body")
                widget.insert("end", "\n", "body")

            i += 1

    def _view_meeting_full(self):
        """📄 전체 보기 — 4탭: 회의록(TXT) / 회의록(MD) / STT 원본 / 정보 + 저장 버튼"""
        sel = self._tree.selection()
        if not sel:
            messagebox.showwarning("알림", "항목을 선택해주세요.")
            return
        mid  = int(sel[0])
        data = database.get_meeting(mid)

        dlg = tk.Toplevel(self)
        dlg.title(f"📄 전체 보기 — {data.get('file_name','')}")
        dlg.resizable(True, True)

        self.update_idletasks()
        w, h = 980, 760
        x = self.winfo_x() + self.winfo_width() // 2 - w // 2
        y = self.winfo_y() + self.winfo_height() // 2 - h // 2
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.configure(bg=CARD_BG)

        nb = ttk.Notebook(dlg, style="Detail.TNotebook")
        nb.pack(fill="both", expand=True, padx=10, pady=(8, 4))

        orig_summary = data.get("summary_text", "")
        orig_stt     = data.get("stt_text", "")

        # ── 탭 1: 회의록(TXT) — 편집 가능 ──────────────
        txt_frm = tk.Frame(nb, bg=CARD_BG)
        nb.add(txt_frm, text="  📄 회의록(TXT)  ")
        txt_box = scrolledtext.ScrolledText(
            txt_frm, font=("Consolas", 10), wrap="word", bg="#FAFAFA", undo=True)
        txt_box.pack(fill="both", expand=True)
        txt_box.insert("1.0", orig_summary)

        # ── 탭 2: 회의록(MD) — 렌더링 뷰어 ─────────────
        md_frm = tk.Frame(nb, bg="#FFFFFF")
        nb.add(md_frm, text="  📋 회의록(MD)  ")
        md_box = scrolledtext.ScrolledText(
            md_frm, font=("맑은 고딕", 11), wrap="word",
            bg="#FFFFFF", padx=16, pady=12, cursor="arrow")
        md_box.pack(fill="both", expand=True)
        self._render_md(md_box, orig_summary)
        md_box.config(state="disabled")

        # MD 탭 활성화 시 TXT 현재 내용으로 재렌더링
        def _on_tab_changed(event):
            if nb.index(nb.select()) == 1:
                cur_txt = txt_box.get("1.0", "end-1c")
                md_box.config(state="normal")
                md_box.delete("1.0", "end")
                self._render_md(md_box, cur_txt)
                md_box.config(state="disabled")
        nb.bind("<<NotebookTabChanged>>", _on_tab_changed)

        # ── 탭 3: STT 원본 — 편집 가능 ─────────────────
        stt_frm = tk.Frame(nb, bg=CARD_BG)
        nb.add(stt_frm, text="  📝 STT 원본  ")
        stt_box = scrolledtext.ScrolledText(
            stt_frm, font=("맑은 고딕", 11), wrap="word", bg="#FAFAFA", undo=True)
        stt_box.pack(fill="both", expand=True)
        stt_box.insert("1.0", orig_stt)

        # ── 탭 4: 정보 ──────────────────────────────────
        info_frm = tk.Frame(nb, bg=CARD_BG)
        nb.add(info_frm, text="  ℹ 정보  ")
        info_text = (
            f"파일명:      {data.get('file_name','')}\n"
            f"생성일시:    {data.get('created_at','')}\n"
            f"요약 모드:   {data.get('summary_mode','—')}\n\n"
            f"MP3 경로:    {data.get('mp3_local_path','—')}\n"
            f"STT 파일:    {data.get('stt_local_path','—')}\n"
            f"요약 파일:   {data.get('summary_local_path','—')}\n\n"
            f"Drive MP3:   {data.get('drive_mp3_link','—')}\n"
            f"Drive STT:   {data.get('drive_stt_link','—')}\n"
            f"Drive 요약:  {data.get('drive_summary_link','—')}\n\n"
            f"파일크기:    {data.get('file_size_mb',0):.2f} MB\n"
        )
        info_box = scrolledtext.ScrolledText(
            info_frm, font=("Consolas", 10), wrap="word", bg="#FAFAFA")
        info_box.pack(fill="both", expand=True)
        info_box.insert("1.0", info_text)
        info_box.config(state="disabled")

        # ── 버튼 행 ─────────────────────────────────────
        btn_row = tk.Frame(dlg, bg=CARD_BG)
        btn_row.pack(fill="x", padx=10, pady=(2, 8))

        sum_path_full = data.get("summary_local_path", "")
        stt_path_full = data.get("stt_local_path", "")

        def _save_summary():
            new_txt = txt_box.get("1.0", "end-1c")
            cur_stt = stt_box.get("1.0", "end-1c")
            try:
                database.update_meeting_summary(mid, stt_text=cur_stt, summary_text=new_txt)
                if sum_path_full and Path(sum_path_full).exists():
                    Path(sum_path_full).write_text(new_txt, encoding="utf-8")
                self._refresh_list()
                self._sum_detail_box.delete("1.0", "end")
                self._sum_detail_box.insert("1.0", new_txt)
                messagebox.showinfo("저장 완료", "회의록이 저장됐습니다.")
            except Exception as e:
                messagebox.showerror("저장 오류", str(e))

        def _save_stt():
            new_stt = stt_box.get("1.0", "end-1c")
            cur_txt = txt_box.get("1.0", "end-1c")
            try:
                database.update_meeting_summary(mid, stt_text=new_stt, summary_text=cur_txt)
                if stt_path_full and Path(stt_path_full).exists():
                    Path(stt_path_full).write_text(new_stt, encoding="utf-8")
                self._refresh_list()
                self._stt_detail_box.delete("1.0", "end")
                self._stt_detail_box.insert("1.0", new_stt)
                messagebox.showinfo("저장 완료", "STT 원본이 저장됐습니다.")
            except Exception as e:
                messagebox.showerror("저장 오류", str(e))

        def _open_file(p):
            if p and Path(p).exists():
                if sys.platform == "win32":
                    os.startfile(p)
                else:
                    subprocess.Popen(["xdg-open", p])
            else:
                messagebox.showwarning("알림", f"파일을 찾을 수 없습니다:\n{p}")

        self._btn(btn_row, "💾 회의록 저장", SUCCESS,
                  _save_summary, w=14).pack(side="left", padx=4)
        self._btn(btn_row, "💾 STT 저장", "#7D6608",
                  _save_stt, w=12).pack(side="left", padx=4)
        if sum_path_full and Path(sum_path_full).exists():
            self._btn(btn_row, "📂 파일 열기", ACCENT,
                      lambda p=sum_path_full: _open_file(p), w=12).pack(side="left", padx=4)
        self._btn(btn_row, "닫기", TEXT_LIGHT,
                  dlg.destroy, w=10).pack(side="right", padx=4)

    # ── 이전 버전 하위 호환 ─────────────────────────────
    def _view_meeting(self):
        self._view_meeting_full()

    def _print_meeting(self):
        """🖨 출력·인쇄 — 로컬 / 네트워크 프린터 선택"""
        sel = self._tree.selection()
        if not sel:
            messagebox.showwarning("알림", "인쇄할 항목을 선택해주세요.")
            return
        mid  = int(sel[0])
        data = database.get_meeting(mid)
        sum_path = data.get("summary_local_path", "")

        if not sum_path or not Path(sum_path).exists():
            summary_text = data.get("summary_text", "")
            if not summary_text:
                messagebox.showwarning("알림", "요약 내용이 없습니다.")
                return
            tmp_path = Path(config.APP_DATA_DIR) / f"_tmp_print_{data.get('file_name','temp')}.md"
            tmp_path.write_text(summary_text, encoding="utf-8")
            sum_path = str(tmp_path)

        # 네트워크 프린터 IP 설정 여부 확인
        net_ip   = self._cfg.get("net_printer_ip", "").strip()
        net_name = self._cfg.get("net_printer_name", "printer").strip()

        if net_ip:
            # 인쇄 방법 선택 메뉴
            menu = tk.Menu(self, tearoff=0)
            menu.add_command(
                label="🖥  로컬 프린터 (기본)",
                command=lambda: self._do_print_local(sum_path))
            menu.add_command(
                label=f"🌐  네트워크 프린터 ({net_ip})",
                command=lambda: self._do_print_network(sum_path, net_ip, net_name))
            try:
                menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
            finally:
                menu.grab_release()
        else:
            self._do_print_local(sum_path)

    def _do_print_local(self, sum_path: str):
        """로컬 기본 프린터로 인쇄"""
        ok, msg = fm.print_file(sum_path)
        if not ok:
            messagebox.showerror("인쇄 오류", msg)

    def _do_print_network(self, sum_path: str, ip: str, printer_name: str):
        """네트워크 IP 프린터로 인쇄"""
        ok, msg = fm.print_to_network(sum_path, ip, printer_name)
        if not ok:
            messagebox.showerror("네트워크 인쇄 오류", msg)
        else:
            messagebox.showinfo("완료", msg)

    # ── 화자이름 변경 ────────────────────────────────────
    def _rename_speaker_dialog(self):
        """✏ 화자이름 변경 — STT 원문 자동 감지 + 일괄 치환"""
        import re
        sel = self._tree.selection()
        if not sel:
            messagebox.showwarning("알림", "항목을 선택해주세요.")
            return
        mid  = int(sel[0])
        data = database.get_meeting(mid)
        stt_text     = data.get("stt_text", "")
        summary_text = data.get("summary_text", "")
        if not stt_text:
            messagebox.showwarning("알림", "STT 원문이 없습니다.")
            return

        # 화자 패턴 자동 감지 (CLOVA/Gemini/Whisper 공통 패턴)
        # 형식 1: [화자1], [화자 1] — CLOVA STT 출력 형식 (브래킷)
        bracket_nums = re.findall(r'\[화자\s*(\d+)\]', stt_text)
        bracket_speakers = [f"[화자{n}]" for n in sorted(set(bracket_nums), key=int)]

        # 형식 2: 화자1:, Speaker 1:, 이름: — 콜론 구분 형식
        colon_raw = re.findall(
            r'^([가-힣A-Za-z_][\w가-힣]*(?:\s*\d+)?)\s*:', stt_text, re.MULTILINE)
        colon_speakers = sorted(set(colon_raw), key=lambda s: (
            not bool(re.match(r'^(화자|Speaker|SPEAKER)', s)), s))

        speakers = bracket_speakers + [s for s in colon_speakers
                                       if s not in bracket_speakers]
        if not speakers:
            messagebox.showinfo("알림",
                "화자 패턴을 감지하지 못했습니다.\n\n"
                "지원 형식:\n"
                "  • [화자1] 내용 ... (CLOVA STT)\n"
                "  • 화자1: 내용 ... (일반 형식)")
            return

        # 팝업 다이얼로그
        dlg = tk.Toplevel(self)
        dlg.title("✏ 화자이름 변경")
        dlg.resizable(False, False)
        dlg.grab_set()
        dlg.configure(bg=BG)
        self.update_idletasks()
        w, h = 420, min(120 + len(speakers) * 40, 520)
        x = self.winfo_x() + self.winfo_width() // 2 - w // 2
        y = self.winfo_y() + self.winfo_height() // 2 - h // 2
        dlg.geometry(f"{w}x{h}+{x}+{y}")

        tk.Label(dlg, text="감지된 화자명을 원하는 이름으로 변경하세요.",
                 font=FONT_SMALL, bg=BG, fg=TEXT_LIGHT).pack(pady=(10, 4))

        frm = tk.Frame(dlg, bg=CARD_BG, relief="flat", bd=1)
        frm.pack(fill="both", expand=True, padx=16, pady=4)

        entries = {}
        for spk in speakers:
            row = tk.Frame(frm, bg=CARD_BG)
            row.pack(fill="x", pady=3, padx=10)
            tk.Label(row, text=f"{spk}:", font=FONT_BODY,
                     bg=CARD_BG, fg=TEXT, width=18, anchor="w").pack(side="left")
            var = tk.StringVar(value=spk)
            tk.Entry(row, textvariable=var, font=FONT_BODY, width=18).pack(side="left")
            entries[spk] = var

        scope_var = tk.IntVar(value=3)  # 1=STT만, 2=요약만, 3=둘다
        scope_frm = tk.Frame(dlg, bg=BG)
        scope_frm.pack(pady=4)
        tk.Label(scope_frm, text="적용 범위:", font=FONT_SMALL,
                 bg=BG, fg=TEXT).pack(side="left", padx=6)
        for label, val in [("STT+요약", 3), ("STT만", 1), ("요약만", 2)]:
            tk.Radiobutton(scope_frm, text=label, variable=scope_var, value=val,
                           font=FONT_SMALL, bg=BG).pack(side="left", padx=4)

        def _apply():
            mapping = {old: var.get().strip() or old
                       for old, var in entries.items()}
            scope = scope_var.get()

            new_stt = stt_text
            new_sum = summary_text
            for old, new in mapping.items():
                if old == new:
                    continue
                if old.startswith("[") and old.endswith("]"):
                    # [화자N] 브래킷 형식 치환
                    repl_new = f"[{new}]"
                    if scope in (1, 3):
                        new_stt = new_stt.replace(old, repl_new)
                    if scope in (2, 3):
                        new_sum = new_sum.replace(old, repl_new)
                else:
                    # 콜론 형식 치환
                    pattern = re.compile(r'^' + re.escape(old) + r'\s*:', re.MULTILINE)
                    repl = f"{new}:"
                    if scope in (1, 3):
                        new_stt = pattern.sub(repl, new_stt)
                    if scope in (2, 3):
                        new_sum = re.sub(re.escape(old), new, new_sum)

            # DB 업데이트
            database.update_meeting_summary(mid, stt_text=new_stt, summary_text=new_sum)

            # 로컬 파일 업데이트
            for path_key, text in [("stt_local_path", new_stt),
                                    ("summary_local_path", new_sum)]:
                fpath = data.get(path_key, "")
                if fpath and Path(fpath).exists():
                    try:
                        Path(fpath).write_text(text, encoding="utf-8")
                    except Exception:
                        pass

            # 화면 즉시 갱신
            self._sum_detail_box.delete("1.0", "end")
            self._sum_detail_box.insert("1.0", new_sum)
            self._stt_detail_box.delete("1.0", "end")
            self._stt_detail_box.insert("1.0", new_stt)

            dlg.destroy()
            messagebox.showinfo("완료", "화자이름이 변경되었습니다.")

        btn_row = tk.Frame(dlg, bg=BG)
        btn_row.pack(pady=8)
        self._btn(btn_row, "✅ 적용", SUCCESS, _apply, w=10).pack(side="left", padx=6)
        self._btn(btn_row, "취소", TEXT_LIGHT, dlg.destroy, w=8).pack(side="left")

    # ── 공유 드롭다운 ────────────────────────────────────
    def _share_menu(self):
        """📤 공유 ▼ — 드롭다운 메뉴"""
        sel = self._tree.selection()
        if not sel:
            messagebox.showwarning("알림", "공유할 항목을 선택해주세요.")
            return
        mid  = int(sel[0])
        data = database.get_meeting(mid)

        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="📋  클립보드 복사",
                         command=lambda: self._share_clipboard(data))
        menu.add_command(label="✉   이메일 전송",
                         command=lambda: self._share_email(data))
        menu.add_command(label="💬  카카오톡 공유",
                         command=lambda: self._share_kakao(data))
        menu.add_separator()
        # v4.0.5: 녹음파일(MP3) 자체를 보내기 — 카톡·슬랙 창에 Ctrl+V
        mp3 = data.get("mp3_local_path") or ""
        audio_menu = tk.Menu(menu, tearoff=0)
        self._fill_audio_share_menu(audio_menu, mp3)
        menu.add_cascade(label="🎙  녹음파일(MP3) 보내기", menu=audio_menu,
                         state="normal" if (mp3 and Path(mp3).is_file()) else "disabled")
        menu.add_separator()
        menu.add_command(label="📁  파일 탐색기에서 열기",
                         command=lambda: self._share_explorer(data))
        try:
            menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
        finally:
            menu.grab_release()

    # ── 녹음파일 보내기 (v4.0.5) ─────────────────────────
    def _fill_audio_share_menu(self, menu, path: str):
        menu.add_command(
            label="📋  파일 복사 → 카톡·슬랙 채팅창에 Ctrl+V",
            command=lambda: self._audio_copy_clipboard(path))
        menu.add_command(
            label="📁  탐색기에서 보기 (드래그해서 전송)",
            command=lambda: fm.open_file_in_explorer(path))
        menu.add_command(
            label="🎧  기본 플레이어로 열기",
            command=lambda: self._audio_open_default(path))

    def _share_audio_file(self, path):
        """플레이어 위젯의 '📤 보내기' 버튼 — 드롭다운 메뉴"""
        if not path or not Path(path).is_file():
            messagebox.showwarning("알림", "보낼 녹음파일이 없습니다.")
            return
        menu = tk.Menu(self, tearoff=0)
        self._fill_audio_share_menu(menu, path)
        try:
            menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
        finally:
            menu.grab_release()

    def _audio_copy_clipboard(self, path: str):
        ok, msg = fm.copy_files_to_clipboard([path])
        if ok:
            messagebox.showinfo(
                "파일 복사 완료",
                f"녹음파일이 클립보드에 복사되었습니다.\n\n{msg}\n\n"
                "카카오톡 PC · 슬랙 · 메일 등 보낼 곳의 입력창에서\n"
                "Ctrl+V 를 누르면 파일이 첨부/전송됩니다.")
        else:
            messagebox.showerror("파일 복사 실패", msg)

    def _audio_open_default(self, path: str):
        try:
            if sys.platform == "win32":
                os.startfile(path)
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            messagebox.showerror("열기 실패", str(e))

    def _share_clipboard(self, data: dict):
        """📋 클립보드에 요약 텍스트 복사"""
        text = data.get("summary_text", "")
        if not text:
            messagebox.showwarning("알림", "요약 내용이 없습니다.")
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        messagebox.showinfo("완료", "회의록 요약이 클립보드에 복사되었습니다.")

    def _share_email(self, data: dict):
        """✉ 기본 메일 클라이언트로 이메일 전송"""
        import urllib.parse
        # safe="" 전면 인코딩 시 URL 길이 폭발 → 본문은 앞 2000자만, 줄바꿈 보존
        subject = urllib.parse.quote(
            f"[회의록] {data.get('file_name', '회의록')}", safe="")
        raw_body = data.get("summary_text", "")[:2000]
        body = urllib.parse.quote(raw_body, safe="\r\n")
        webbrowser.open(f"mailto:?subject={subject}&body={body}")

    def _share_kakao(self, data: dict):
        """💬 카카오톡 공유 — MD → PDF 변환 후 파일 탐색기 오픈"""
        summary_text = data.get("summary_text", "")
        if not summary_text:
            messagebox.showwarning("알림", "요약 내용이 없습니다.")
            return

        file_name = data.get("file_name", "회의록")
        pdf_name  = f"{Path(file_name).stem}_회의록.pdf"
        pdf_path  = str(Path(config.SUMMARY_SAVE_DIR) / pdf_name)

        ok, result = fm.export_pdf(summary_text, pdf_path,
                                   title=Path(file_name).stem)
        if ok:
            fm.open_file_in_explorer(result)
            messagebox.showinfo(
                "카카오톡 공유",
                f"PDF 파일이 생성되었습니다.\n\n"
                f"파일명: {Path(result).name}\n\n"
                "파일 탐색기에서 PDF 파일을\n"
                "카카오톡 채팅창으로 드래그하여 전송하세요.")
        else:
            # PDF 변환 실패 시 클립보드 복사 폴백
            self.clipboard_clear()
            self.clipboard_append(summary_text)
            messagebox.showinfo(
                "카카오톡 공유",
                f"PDF 변환 실패: {result}\n\n"
                "회의록 텍스트를 클립보드에 복사했습니다.\n"
                "카카오톡에 붙여넣기(Ctrl+V) 해주세요.")

    def _share_explorer(self, data: dict):
        """📁 파일 탐색기에서 열기"""
        sum_path = data.get("summary_local_path", "")
        if sum_path and Path(sum_path).exists():
            fm.open_file_in_explorer(sum_path)
        else:
            fm.open_file_in_explorer(str(config.SUMMARY_SAVE_DIR))

    # 구버전 하위 호환
    def _share_meeting(self):
        sel = self._tree.selection()
        if sel:
            self._share_menu()

    def _find_replace_dialog(self):
        """🔍 찾기/바꾸기 — 회의록 요약 텍스트에서 검색 및 치환"""
        sel = self._tree.selection()
        if not sel:
            messagebox.showwarning("알림", "항목을 선택해주세요.")
            return

        mid  = int(sel[0])
        data = self._selected_meeting_data

        dlg = tk.Toplevel(self)
        dlg.title("🔍 찾기 / 바꾸기")
        dlg.resizable(False, False)
        dlg.configure(bg=CARD_BG)

        self.update_idletasks()
        x = self.winfo_x() + self.winfo_width() // 2 - 230
        y = self.winfo_y() + self.winfo_height() // 2 - 120
        dlg.geometry(f"460x260+{x}+{y}")

        # ── 입력 필드 ─────────────────────────────────────
        pad = dict(padx=20, pady=4)

        tk.Label(dlg, text="찾기 / 바꾸기", font=FONT_H2,
                 bg=CARD_BG, fg=TEXT).pack(pady=(14, 4))
        ttk.Separator(dlg).pack(fill="x", padx=20, pady=2)

        find_frm = tk.Frame(dlg, bg=CARD_BG)
        find_frm.pack(fill="x", **pad)
        tk.Label(find_frm, text="찾기:", font=FONT_BODY, bg=CARD_BG, fg=TEXT,
                 width=7, anchor="w").pack(side="left")
        find_var = tk.StringVar()
        find_entry = tk.Entry(find_frm, textvariable=find_var, font=FONT_BODY, width=36)
        find_entry.pack(side="left", padx=(0, 4))

        repl_frm = tk.Frame(dlg, bg=CARD_BG)
        repl_frm.pack(fill="x", **pad)
        tk.Label(repl_frm, text="바꾸기:", font=FONT_BODY, bg=CARD_BG, fg=TEXT,
                 width=7, anchor="w").pack(side="left")
        repl_var = tk.StringVar()
        repl_entry = tk.Entry(repl_frm, textvariable=repl_var, font=FONT_BODY, width=36)
        repl_entry.pack(side="left", padx=(0, 4))

        # 대소문자 무시 옵션
        opt_frm = tk.Frame(dlg, bg=CARD_BG)
        opt_frm.pack(fill="x", padx=20, pady=(0, 4))
        nocase_var = tk.BooleanVar(value=True)
        tk.Checkbutton(opt_frm, text="대소문자 무시", variable=nocase_var,
                       bg=CARD_BG, font=FONT_SMALL, fg=TEXT,
                       activebackground=CARD_BG).pack(side="left")

        status_var = tk.StringVar(value="")
        tk.Label(dlg, textvariable=status_var, font=FONT_SMALL,
                 bg=CARD_BG, fg=TEXT_LIGHT).pack()

        # ── 내부 상태 ──────────────────────────────────────
        state = {"last_pos": "1.0", "count": 0}
        TAG = "fr_highlight"
        self._sum_detail_box.tag_config(TAG, background="#F9E79F", foreground="#000000")

        def _clear_tags():
            self._sum_detail_box.tag_remove(TAG, "1.0", "end")

        def _find_next(from_pos=None):
            keyword = find_var.get()
            if not keyword:
                status_var.set("찾을 내용을 입력하세요.")
                return None
            _clear_tags()
            start = from_pos or state["last_pos"]
            pos = self._sum_detail_box.search(
                keyword, start, stopindex="end",
                nocase=nocase_var.get()
            )
            if not pos:
                # 처음부터 다시
                pos = self._sum_detail_box.search(
                    keyword, "1.0", stopindex="end",
                    nocase=nocase_var.get()
                )
                if not pos:
                    status_var.set("⚠ 찾을 수 없습니다.")
                    state["last_pos"] = "1.0"
                    return None
            end_pos = f"{pos}+{len(keyword)}c"
            self._sum_detail_box.tag_add(TAG, pos, end_pos)
            self._sum_detail_box.see(pos)
            state["last_pos"] = end_pos
            status_var.set(f"발견: {pos}")
            return pos, end_pos

        def _replace_one():
            result = _find_next()
            if not result:
                return
            pos, end_pos = result
            self._sum_detail_box.delete(pos, end_pos)
            self._sum_detail_box.insert(pos, repl_var.get())
            state["last_pos"] = f"{pos}+{len(repl_var.get())}c"
            _find_next(state["last_pos"])

        def _replace_all():
            keyword = find_var.get()
            replacement = repl_var.get()
            if not keyword:
                status_var.set("찾을 내용을 입력하세요.")
                return
            _clear_tags()
            content = self._sum_detail_box.get("1.0", "end-1c")
            import re as _re
            flags = _re.IGNORECASE if nocase_var.get() else 0
            new_content, count = _re.subn(_re.escape(keyword), replacement, content, flags=flags)
            if count == 0:
                status_var.set("⚠ 찾을 수 없습니다.")
                return
            # 텍스트 박스 갱신
            self._sum_detail_box.delete("1.0", "end")
            self._sum_detail_box.insert("1.0", new_content)
            state["last_pos"] = "1.0"
            # DB + 로컬 파일 저장
            stt_text = data.get("stt_text", "")
            database.update_meeting_summary(mid, stt_text=stt_text, summary_text=new_content)
            fpath = data.get("summary_local_path", "")
            if fpath and Path(fpath).exists():
                try:
                    Path(fpath).write_text(new_content, encoding="utf-8")
                except Exception:
                    pass
            self._selected_meeting_data["summary_text"] = new_content
            status_var.set(f"✅ {count}건 바꾸기 완료 — 저장됨")

        # ── 버튼 행 ────────────────────────────────────────
        ttk.Separator(dlg).pack(fill="x", padx=20, pady=6)
        btn_frm = tk.Frame(dlg, bg=CARD_BG)
        btn_frm.pack(pady=4)
        self._btn(btn_frm, "다음 찾기", ACCENT, _find_next, w=11).pack(side="left", padx=4)
        self._btn(btn_frm, "바꾸기", "#8E44AD", _replace_one, w=10).pack(side="left", padx=4)
        self._btn(btn_frm, "모두 바꾸기", SUCCESS, _replace_all, w=11).pack(side="left", padx=4)
        self._btn(btn_frm, "닫기", TEXT_LIGHT, lambda: (dlg.destroy(), _clear_tags()), w=8).pack(side="left", padx=4)

        dlg.protocol("WM_DELETE_WINDOW", lambda: (dlg.destroy(), _clear_tags()))
        find_entry.focus_set()
        find_entry.bind("<Return>", lambda e: _find_next())

    def _delete_meeting(self):
        sel = self._tree.selection()
        if not sel:
            messagebox.showwarning("알림", "삭제할 항목을 선택해주세요.")
            return
        if messagebox.askyesno("확인", "선택한 항목을 삭제할까요?\n(DB에서만 삭제되며 로컬 파일은 유지됩니다)"):
            database.delete_meeting(int(sel[0]))
            self._refresh_list()
            self._sum_detail_box.delete("1.0", "end")
            self._stt_detail_box.delete("1.0", "end")
            self._list_player.clear()

    # ════════════════════════════════════════════════════
    # 설정 기능
    # ════════════════════════════════════════════════════
    # ════════════════════════════════════════════════════
    # Google Drive 설정 기능
    # ════════════════════════════════════════════════════
    def _refresh_drive_status(self):
        """Drive 인증 상태 라벨 갱신"""
        if not hasattr(self, "_drive_status_var"):
            return
        st = gdrive.get_credentials_status()
        color_map = {
            "authenticated": SUCCESS,
            "need_auth": WARNING,
            "no_credentials": DANGER,
            "no_package": DANGER,
        }
        icon_map = {
            "authenticated": "✅",
            "need_auth": "⚠",
            "no_credentials": "❌",
            "no_package": "❌",
        }
        status = st["status"]
        icon = icon_map.get(status, "❌")
        self._drive_status_var.set(f"{icon} {st['msg']}")
        self._drive_status_lbl.config(
            fg=color_map.get(status, DANGER))

    def _browse_credentials_file(self):
        """OAuth 클라이언트 JSON 파일 선택 및 복사"""
        path = filedialog.askopenfilename(
            title="Google OAuth 클라이언트 JSON 선택",
            filetypes=[("JSON 파일", "*.json"), ("모든 파일", "*.*")])
        if not path:
            return
        ok, msg = gdrive.save_credentials_file(path)
        if ok:
            self._cred_file_var.set(str(config.CREDENTIALS_FILE))
            self._refresh_drive_status()
            messagebox.showinfo("완료", f"✅ {msg}\n\n이제 'Google 인증' 버튼을 클릭하세요.")
        else:
            messagebox.showerror("오류", msg)

    def _drive_authenticate(self):
        """브라우저 OAuth 인증 실행"""
        st = gdrive.get_credentials_status()
        if st["status"] == "no_credentials":
            messagebox.showwarning("알림",
                                   "OAuth 자격증명 파일이 없습니다.\n"
                                   "'📂 파일 선택'으로 google_credentials.json을 등록해주세요.\n\n"
                                   "'📋 설정 방법' 버튼을 클릭하면 발급 방법을 확인할 수 있습니다.")
            return
        if st["status"] == "no_package":
            messagebox.showerror("오류", "google-auth 패키지가 설치되지 않았습니다.")
            return
        messagebox.showinfo("인증 시작",
                            "브라우저가 열립니다.\nGoogle 계정으로 로그인하여 권한을 허용해주세요.")
        self._drive_status_var.set("⏳ 인증 진행 중...")
        self.update()

        def run_auth():
            ok, msg = gdrive.authenticate()
            self.after(0, lambda: self._on_drive_auth_done(ok, msg))

        threading.Thread(target=run_auth, daemon=True).start()

    def _on_drive_auth_done(self, ok: bool, msg: str):
        self._refresh_drive_status()
        if ok:
            messagebox.showinfo("인증 완료", f"✅ {msg}")
        else:
            messagebox.showerror("인증 실패", msg)

    def _drive_revoke(self):
        """Drive 연결 해제"""
        if not messagebox.askyesno("확인", "Google Drive 연결을 해제할까요?"):
            return
        ok, msg = gdrive.revoke_token()
        self._refresh_drive_status()
        if ok:
            messagebox.showinfo("완료", f"✅ {msg}")
        else:
            messagebox.showerror("오류", msg)

    def _save_drive_auto_setting(self):
        """자동 업로드 체크박스 상태 저장"""
        self._cfg["drive_auto_upload"] = self._drive_auto_var.get()
        config.save_config(self._cfg)

    def _save_obs_setting(self):
        """Obsidian 연동 설정 저장"""
        self._cfg["obsidian_auto_save"] = self._obs_auto_var.get()
        self._cfg["obsidian_meeting_dir"] = self._obs_dir_var.get()
        config.save_config(self._cfg)

    def _show_drive_setup_guide(self):
        """Google Drive OAuth 자격증명 발급 방법 안내 팝업"""
        dlg = tk.Toplevel(self)
        dlg.title("📋 Google Drive 연동 설정 방법")
        dlg.resizable(True, True)
        dlg.grab_set()

        self.update_idletasks()
        w, h = 600, 580
        x = self.winfo_x() + self.winfo_width() // 2 - w // 2
        y = self.winfo_y() + self.winfo_height() // 2 - h // 2
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.configure(bg=CARD_BG)

        tk.Label(dlg, text="☁ Google Drive 연동 설정 방법",
                 font=FONT_H2, bg=CARD_BG, fg=TEXT).pack(pady=(16, 4), padx=20, anchor="w")
        ttk.Separator(dlg).pack(fill="x", padx=20, pady=6)

        guide_text = (
            "【 개요 】\n"
            "각 사용자가 본인의 Google Cloud 프로젝트에서\n"
            "OAuth 2.0 자격증명을 직접 발급하여 사용합니다.\n"
            "이 방식은 사용자 본인의 Drive에만 저장되므로 안전합니다.\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "【 Step 1. Google Cloud Console 접속 】\n"
            "  → console.cloud.google.com 접속\n"
            "  → Google 계정으로 로그인\n\n"
            "【 Step 2. 프로젝트 생성 】\n"
            "  → 상단 프로젝트 선택 → '새 프로젝트' → 이름 입력 → 만들기\n\n"
            "【 Step 3. Google Drive API 사용 설정 】\n"
            "  → 좌측 메뉴 'API 및 서비스' → '라이브러리'\n"
            "  → 'Google Drive API' 검색 → '사용' 클릭\n\n"
            "【 Step 4. OAuth 동의 화면 설정 】\n"
            "  → '사용자 인증 정보' → 'OAuth 동의 화면'\n"
            "  → 유형: '외부' 선택 → 앱 이름 입력 → 저장\n"
            "  → '테스트 사용자'에 본인 Gmail 추가\n\n"
            "【 Step 5. OAuth 클라이언트 ID 생성 】\n"
            "  → '사용자 인증 정보' → '+ 사용자 인증 정보 만들기'\n"
            "  → 'OAuth 클라이언트 ID' 선택\n"
            "  → 애플리케이션 유형: '데스크톱 앱' 선택\n"
            "  → 이름 입력 → '만들기'\n\n"
            "【 Step 6. JSON 다운로드 】\n"
            "  → 생성된 클라이언트 ID 옆 다운로드 버튼(↓) 클릭\n"
            "  → JSON 파일 저장 (예: client_secret_xxx.json)\n\n"
            "【 Step 7. 이 앱에 등록 】\n"
            "  → 설정 탭 → '📂 파일 선택' → 다운로드한 JSON 선택\n"
            "  → '🔐 Google 인증' 클릭 → 브라우저에서 Google 로그인\n"
            "  → 완료!\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "✅ 이후 변환 완료 시 자동으로 본인 Drive에 업로드됩니다.\n"
            "⚠ 다른 사람의 Drive가 아닌 본인 Drive에만 업로드됩니다."
        )

        txt = scrolledtext.ScrolledText(
            dlg, font=FONT_BODY, wrap="word", bg="#FAFAFA",
            relief="solid", bd=1, height=22)
        txt.pack(fill="both", expand=True, padx=20, pady=4)
        txt.insert("1.0", guide_text)
        txt.config(state="disabled")

        btn_row = tk.Frame(dlg, bg=CARD_BG)
        btn_row.pack(pady=10)
        self._btn(btn_row, "🌐 Google Cloud Console 열기", ACCENT,
                  lambda: webbrowser.open("https://console.cloud.google.com/apis/credentials"),
                  w=30).pack(side="left", padx=6)
        self._btn(btn_row, "닫기", TEXT_LIGHT,
                  dlg.destroy, w=8).pack(side="left", padx=6)

    # ── 네트워크 프린터 설정 메서드 ─────────────────────
    def _save_net_printer(self):
        """네트워크 프린터 IP / 이름 저장"""
        ip   = self._net_printer_ip_var.get().strip()
        name = self._net_printer_name_var.get().strip() or "printer"
        self._cfg["net_printer_ip"]   = ip
        self._cfg["net_printer_name"] = name
        config.save_config(self._cfg)
        self._net_printer_status_var.set(
            f"✅ 저장 완료 ({ip})" if ip else "✅ 저장 완료 (로컬 전용)")

    def _refresh_printer_list(self):
        """로컬 PC 프린터 목록 조회 및 Listbox 갱신"""
        self._net_printer_status_var.set("프린터 목록 조회 중...")
        self.update_idletasks()
        printers = []
        try:
            import win32print  # type: ignore
            raw = win32print.EnumPrinters(
                win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS,
                None, 2)
            default_name = ""
            try:
                default_name = win32print.GetDefaultPrinter()
            except Exception:
                pass
            for info in raw:
                name = info["pPrinterName"]
                label = f"★ {name} (기본)" if name == default_name else f"  {name}"
                printers.append((label, name))
        except ImportError:
            # pywin32 미설치 — 대체 방법 (wmic)
            import subprocess, sys
            if sys.platform == "win32":
                try:
                    result = subprocess.run(
                        ["wmic", "printer", "get", "Name"],
                        capture_output=True, text=True, timeout=8)
                    for line in result.stdout.splitlines():
                        line = line.strip()
                        if line and line.lower() != "name":
                            printers.append((line, line))
                except Exception:
                    pass
        except Exception as e:
            self._net_printer_status_var.set(f"❌ 조회 실패: {str(e)[:60]}")
            return

        self._printer_listbox.delete(0, "end")
        self._printer_data = [p[1] for p in printers]  # 실제 프린터명 저장
        for label, _ in printers:
            self._printer_listbox.insert("end", label)

        if printers:
            self._net_printer_status_var.set(f"✅ {len(printers)}개 프린터 조회 완료")
        else:
            self._net_printer_status_var.set("프린터를 찾을 수 없습니다.")

    def _set_default_printer(self):
        """선택한 프린터를 기본 프린터로 설정"""
        sel = self._printer_listbox.curselection()
        if not sel:
            messagebox.showwarning("알림", "목록에서 프린터를 선택해주세요.")
            return
        idx = sel[0]
        printer_data = getattr(self, "_printer_data", [])
        if idx >= len(printer_data):
            return
        printer_name = printer_data[idx]
        try:
            import win32print  # type: ignore
            win32print.SetDefaultPrinter(printer_name)
            self._cfg["net_printer_name"] = printer_name
            self._cfg["net_printer_ip"]   = ""
            config.save_config(self._cfg)
            self._net_printer_status_var.set(f"✅ 기본 프린터 설정 완료: {printer_name}")
            # 목록 새로고침 (기본 표시 업데이트)
            self.after(200, self._refresh_printer_list)
        except ImportError:
            # pywin32 없이 레지스트리 방법 시도
            try:
                import subprocess
                subprocess.run(
                    ["rundll32", "printui.dll,PrintUIEntry",
                     "/y", "/n", printer_name],
                    timeout=5)
                self._cfg["net_printer_name"] = printer_name
                config.save_config(self._cfg)
                self._net_printer_status_var.set(f"✅ 기본 프린터 설정 완료: {printer_name}")
                self.after(200, self._refresh_printer_list)
            except Exception as e:
                self._net_printer_status_var.set(f"❌ 설정 실패: {str(e)[:60]}")
        except Exception as e:
            self._net_printer_status_var.set(f"❌ 설정 실패: {str(e)[:60]}")

    def _test_net_printer(self):
        """네트워크 프린터 연결 테스트 (ping)"""
        ip = self._net_printer_ip_var.get().strip()
        if not ip:
            messagebox.showwarning("알림", "프린터 IP를 입력해주세요.")
            return
        self._net_printer_status_var.set("연결 확인 중...")
        self.update_idletasks()

        def _ping():
            import subprocess, sys
            msg = "❌ 알 수 없는 오류"   # 명시적 초기화 (Agent 검증 반영)
            try:
                if sys.platform == "win32":
                    result = subprocess.run(
                        ["ping", "-n", "1", "-w", "2000", ip],
                        capture_output=True, text=True, timeout=5)
                else:
                    result = subprocess.run(
                        ["ping", "-c", "1", "-W", "2", ip],
                        capture_output=True, text=True, timeout=5)
                ok = result.returncode == 0
                msg = f"✅ {ip} 응답 확인" if ok else f"❌ {ip} 응답 없음 (방화벽 또는 IP 확인)"
            except Exception as e:
                msg = f"❌ 테스트 실패: {str(e)[:60]}"
            final_msg = msg   # lambda closure 안전 캡처
            self.after(0, lambda: self._net_printer_status_var.set(final_msg))

        threading.Thread(target=_ping, daemon=True).start()

    def _toggle_gpt_key_vis(self):
        self._gpt_show = not self._gpt_show
        self._gpt_entry.config(show="" if self._gpt_show else "*")

    def _save_gpt_key(self):
        self._cfg["chatgpt_api_key"] = self._gpt_key_var.get().strip()
        config.save_config(self._cfg)
        self._gpt_status_var.set("✅ API 키 저장 완료")

    def _test_gpt(self):
        key = self._gpt_key_var.get().strip()
        if not key:
            messagebox.showwarning("알림", "OpenAI API 키를 입력해주세요.")
            return
        self._gpt_status_var.set("연결 테스트 중...")
        self.update_idletasks()

        def _run():
            try:
                import openai
                client = openai.OpenAI(api_key=key)
                models = list(client.models.list())
                msg = f"연결 성공! (gpt-4o 포함 {len(models)}개 모델)"
                self.after(0, lambda: self._gpt_status_var.set(f"✅ {msg}"))
            except ImportError:
                self.after(0, lambda: self._gpt_status_var.set(
                    "❌ openai 패키지 미설치: pip install openai"))
            except Exception as e:
                err_msg = str(e)[:80]
                self.after(0, lambda: self._gpt_status_var.set(f"❌ {err_msg}"))

        threading.Thread(target=_run, daemon=True).start()

    def _toggle_gem_key_vis(self):
        self._gem_show = not self._gem_show
        self._gem_entry.config(show="" if self._gem_show else "*")

    def _toggle_cl_key_vis(self):
        self._cl_show = not self._cl_show
        self._cl_entry.config(show="" if self._cl_show else "*")

    def _save_cl_key(self):
        self._cfg["claude_api_key"] = self._cl_key_var.get().strip()
        config.save_config(self._cfg)
        self._cl_status_var.set("✅ API 키 저장 완료")

    def _test_cl(self):
        key = self._cl_key_var.get().strip()
        if not key:
            messagebox.showwarning("알림", "Claude API 키를 입력해주세요.")
            return
        self._cl_status_var.set("연결 테스트 중...")
        self.update_idletasks()
        def _run():
            ok, msg = claude.test_connection(key)
            self.after(0, lambda: self._cl_status_var.set(
                f"{'✅' if ok else '❌'} {msg}"))
        threading.Thread(target=_run, daemon=True).start()

    def _save_focus_person(self):
        self._cfg["focus_person_enabled"] = bool(self._fp_enabled_var.get())
        self._cfg["focus_person"] = self._fp_name_var.get().strip()
        config.save_config(self._cfg)

    def _save_parish_roster(self):
        self._cfg["parish_roster"] = self._roster_text.get("1.0", "end").strip()
        config.save_config(self._cfg)
        messagebox.showinfo("저장", "본당 조직도를 저장했습니다.")

    def _save_file_ext(self):
        for key, var in self._ext_vars.items():
            self._cfg[key] = var.get()
        config.save_config(self._cfg)

    def _save_name_glossary(self):
        self._cfg["name_glossary"] = self._ng_text.get("1.0", "end").strip()
        config.save_config(self._cfg)
        messagebox.showinfo("저장 완료", "인명·호칭 사전이 저장되었습니다.")

    def _glossary_block(self) -> str:
        """인명 사전 → 교정·요약 프롬프트에 넣을 블록 (비어 있으면 빈 문자열)"""
        g = (self._cfg.get("name_glossary", "") or "").strip()
        if not g:
            return ""
        return ("[인명 사전 — 반드시 이 표기와 역할을 우선]" + chr(10) + g + chr(10) +
                "※ 사전에 있는 인물의 이름이 STT에서 다르게 나오면 사전의 표기로 바로잡는다. "
                "사전에 없는 호칭(회장님 등)을 사전의 인물과 임의로 같은 사람으로 연결하지 않는다.")

    def _sync_custom_prompt(self):
        self._cfg["custom_prompt_enabled"] = self._cp_enabled_var.get()
        self._cfg["custom_prompt_text"] = self._cp_text.get("1.0", "end").strip()
        config.save_config(self._cfg)

    def _reset_custom_prompt(self):
        self._cp_text.delete("1.0", "end")
        self._cp_enabled_var.set(False)
        self._sync_custom_prompt()

    def _refresh_prompt_templates(self):
        templates = self._cfg.get("custom_prompts", [])
        names = [t["name"] for t in templates]
        self._cp_tmpl_cb["values"] = names
        if names:
            self._cp_tmpl_cb.current(0)

    def _load_prompt_template(self):
        sel = self._cp_tmpl_cb.current()
        templates = self._cfg.get("custom_prompts", [])
        if sel < 0 or sel >= len(templates):
            messagebox.showwarning("알림", "불러올 템플릿을 선택해주세요.")
            return
        self._cp_text.delete("1.0", "end")
        self._cp_text.insert("1.0", templates[sel]["text"])

    def _save_prompt_template(self):
        name = simpledialog.askstring("템플릿 이름", "저장할 템플릿 이름:", parent=self)
        if not name or not name.strip():
            return
        name = name.strip()
        text = self._cp_text.get("1.0", "end").strip()
        if not text:
            messagebox.showwarning("알림", "저장할 내용을 입력해주세요.")
            return
        templates = self._cfg.get("custom_prompts", [])
        for t in templates:
            if t["name"] == name:
                t["text"] = text
                break
        else:
            templates = templates[-4:] + [{"name": name, "text": text}]  # 최대 5개
        self._cfg["custom_prompts"] = templates
        config.save_config(self._cfg)
        self._refresh_prompt_templates()
        messagebox.showinfo("저장 완료", f"템플릿 '{name}' 저장 완료!")

    def _delete_prompt_template(self):
        sel = self._cp_tmpl_cb.current()
        templates = self._cfg.get("custom_prompts", [])
        if sel < 0 or sel >= len(templates):
            messagebox.showwarning("알림", "삭제할 템플릿을 선택해주세요.")
            return
        name = templates[sel]["name"]
        if not messagebox.askyesno("삭제 확인", f"템플릿 '{name}'을(를) 삭제하시겠습니까?"):
            return
        templates.pop(sel)
        self._cfg["custom_prompts"] = templates
        config.save_config(self._cfg)
        self._refresh_prompt_templates()

    # ── CLOVA Speech 설정 메서드 ─────────────────────────

    def _toggle_clova_id_vis(self):
        self._clova_id_show = not self._clova_id_show
        self._clova_id_entry.config(show="" if self._clova_id_show else "*")

    def _toggle_clova_secret_vis(self):
        self._clova_secret_show = not self._clova_secret_show
        self._clova_secret_entry.config(show="" if self._clova_secret_show else "*")

    def _save_clova_keys(self):
        self._cfg["clova_invoke_url"] = self._clova_id_var.get().strip()
        self._cfg["clova_secret_key"] = self._clova_secret_var.get().strip()
        config.save_config(self._cfg)
        self._clova_status_var.set("✅ CLOVA API 키 저장 완료")
        # 파이프라인 STT 엔진도 동기화
        self._pipeline_stt_engine = self._cfg.get("stt_engine", "gemini")

    def _save_stt_engine(self):
        eng = self._stt_engine_var.get()
        self._cfg["stt_engine"] = eng
        self._pipeline_stt_engine = eng
        config.save_config(self._cfg)

    def _sum_mode_button_label(self) -> str:
        """v4.0.1 — 파일 선택 옆 요약방식 버튼에 표시할 짧은 라벨"""
        mode_label_map = {
            "topic": "다자간협의", "formal_md": "업무미팅", "ir_md": "IR미팅",
            "flow": "티타임", "phone": "전화통화메모", "lecture_md": "강의요약",
            "speaker": "주간회의", "conference": "컨퍼런스", "org": "단체회의", "homily": "강론",
        }
        return f"🗂 {mode_label_map.get(self._pipeline_sum_mode, self._pipeline_sum_mode)}"

    def _pick_pipeline_sum_mode_a(self):
        """v4.0.1 — 영역 A(녹음/변환) 요약 방식 선택 팝업.
        설정 탭의 '기본 요약 방식' 카드를 대체 — 파일 선택 옆 버튼에서 매 변환 시 지정."""
        dlg = tk.Toplevel(self)
        dlg.title("요약 방식 선택")
        dlg.resizable(False, False)
        dlg.grab_set()

        tk.Label(dlg, text="요약 방식을 선택하세요:", font=FONT_BODY,
                 bg=BG, fg=TEXT).pack(padx=20, pady=(16, 8))

        sum_mode_var = tk.StringVar(value=self._pipeline_sum_mode)
        frm = tk.Frame(dlg, bg=BG)
        frm.pack(padx=20, pady=4)
        for label, val in [
            ("주간회의 — 회의록 앱 파트너 주간회의록", "speaker"),
            ("다자간 협의 — 기관협의·다자간 공식회의·다자간 네트워킹", "topic"),
            ("회의록(업무) — 직전 투자심사 외부 미팅·투자업체 사후관리", "formal_md"),
            ("IR 미팅회의록 — 피투자사 IR 미팅 전문 정리", "ir_md"),
            ("강의 요약 — 학습/세미나 특화", "lecture_md"),
            ("네트워킹(티타임) — 티타임·비공식 네트워킹 대화 정리", "flow"),
            ("전화통화 메모 — 통화 내용 주제별 요약 + 질의응답", "phone"),
            ("컨퍼런스/간담회 — 다수 발표자 행사·세미나·라운드테이블", "conference"),
            ("본당/단체 회의 — 본당 상임위·단체·학교 등 부서/분과(비영리)", "org"),
            ("성당 강론 — 말씀 풀이·예화·생활 실천", "homily"),
        ]:
            if val == "org" and not self._parish:
                continue
            tk.Radiobutton(frm, text=label, variable=sum_mode_var, value=val,
                           bg=BG, font=FONT_BODY, fg=TEXT,
                           activebackground=BG).pack(anchor="w")

        def _ok():
            mode = sum_mode_var.get()
            self._cfg["summary_mode"] = mode
            self._pipeline_sum_mode = mode
            config.save_config(self._cfg)
            self._btn_sum_mode.config(text=self._sum_mode_button_label())
            self._refresh_title_default()
            dlg.destroy()

        btn_row = tk.Frame(dlg, bg=BG)
        btn_row.pack(pady=12)
        self._btn(btn_row, "선택", ACCENT, _ok, w=12).pack(side="left", padx=6)
        self._btn(btn_row, "취소", TEXT_LIGHT, dlg.destroy, w=8).pack(side="left", padx=6)

    def _save_summary_engine(self):
        eng = self._summary_engine_var.get()
        self._cfg["summary_engine"] = eng
        self._pipeline_ai_engine = eng
        config.save_config(self._cfg)

    def _test_clova(self):
        invoke_url = self._clova_id_var.get().strip()
        secret_key = self._clova_secret_var.get().strip()
        if not invoke_url or not secret_key:
            messagebox.showwarning("알림", "Invoke URL과 Secret Key를 모두 입력해주세요.")
            return
        self._clova_status_var.set("연결 테스트 중...")
        self.update()
        ok, msg = clova.test_connection(invoke_url, secret_key)
        self._clova_status_var.set(("✅ " if ok else "❌ ") + msg)

    # ── Gemini 설정 메서드 ───────────────────────────────

    # ── Google Drive 폴더 설정 메서드 ──────────────────────

    def _save_drive_folder_settings(self):
        self._cfg["drive_mp3_folder_name"] = self._drv_mp3_name_var.get().strip() or "녹음파일"
        self._cfg["drive_txt_folder_name"] = self._drv_txt_name_var.get().strip() or "회의록(요약)"
        # URL 또는 ID 모두 허용 — parse_folder_id로 자동 추출
        mp3_raw = self._drv_mp3_id_var.get().strip()
        txt_raw = self._drv_txt_id_var.get().strip()
        mp3_id  = gdrive.parse_folder_id(mp3_raw)
        txt_id  = gdrive.parse_folder_id(txt_raw)
        self._cfg["drive_mp3_folder_id"] = mp3_id
        self._cfg["drive_txt_folder_id"] = txt_id
        if mp3_id != mp3_raw:
            self._drv_mp3_id_var.set(mp3_id)
        if txt_id != txt_raw:
            self._drv_txt_id_var.set(txt_id)
        config.save_config(self._cfg)
        self._drv_folder_status_var.set("✅ 폴더 ID 저장 완료")

    def _ensure_mp3_folder(self):
        name = self._drv_mp3_name_var.get().strip() or "녹음파일"
        self._drv_folder_status_var.set(f"Drive에서 '{name}' 폴더 찾는 중...")
        self.update()

        def _run():
            ok, fid, msg = gdrive.ensure_folder(name)
            def _done():
                if ok:
                    self._drv_mp3_id_var.set(fid)
                    self._cfg["drive_mp3_folder_id"]   = fid
                    self._cfg["drive_mp3_folder_name"] = name
                    config.save_config(self._cfg)
                    self._drv_folder_status_var.set(f"✅ MP3 폴더: {msg}")
                else:
                    self._drv_folder_status_var.set(f"❌ MP3 폴더 실패: {msg}")
            self.after(0, _done)
        threading.Thread(target=_run, daemon=True).start()

    def _ensure_txt_folder(self):
        name = self._drv_txt_name_var.get().strip() or "회의록(요약)"
        self._drv_folder_status_var.set(f"Drive에서 '{name}' 폴더 찾는 중...")
        self.update()

        def _run():
            ok, fid, msg = gdrive.ensure_folder(name)
            def _done():
                if ok:
                    self._drv_txt_id_var.set(fid)
                    self._cfg["drive_txt_folder_id"]   = fid
                    self._cfg["drive_txt_folder_name"] = name
                    config.save_config(self._cfg)
                    self._drv_folder_status_var.set(f"✅ TXT 폴더: {msg}")
                else:
                    self._drv_folder_status_var.set(f"❌ TXT 폴더 실패: {msg}")
            self.after(0, _done)
        threading.Thread(target=_run, daemon=True).start()

    def _ensure_both_folders(self):
        mp3_name = self._drv_mp3_name_var.get().strip() or "녹음파일"
        txt_name = self._drv_txt_name_var.get().strip() or "회의록(요약)"
        self._drv_folder_status_var.set("Drive에서 두 폴더 생성/찾는 중...")
        self.update()

        def _run():
            result = gdrive.init_drive_folders(mp3_name, txt_name)
            def _done():
                msgs = []
                if result["mp3_ok"]:
                    self._drv_mp3_id_var.set(result["mp3_id"])
                    self._cfg["drive_mp3_folder_id"]   = result["mp3_id"]
                    self._cfg["drive_mp3_folder_name"] = mp3_name
                    msgs.append(f"MP3: {result['mp3_msg']}")
                else:
                    msgs.append(f"MP3 실패: {result['mp3_msg']}")
                if result["txt_ok"]:
                    self._drv_txt_id_var.set(result["txt_id"])
                    self._cfg["drive_txt_folder_id"]   = result["txt_id"]
                    self._cfg["drive_txt_folder_name"] = txt_name
                    msgs.append(f"TXT: {result['txt_msg']}")
                else:
                    msgs.append(f"TXT 실패: {result['txt_msg']}")
                config.save_config(self._cfg)
                self._drv_folder_status_var.set(" | ".join(msgs))
            self.after(0, _done)
        threading.Thread(target=_run, daemon=True).start()

    # ── Gemini 설정 메서드 ───────────────────────────────

    def _save_gem_key(self):
        self._cfg["gemini_api_key"] = self._gem_key_var.get().strip()
        config.save_config(self._cfg)
        self._gem_status_var.set("✅ API 키 저장 완료")

    def _test_gem(self):
        key = self._gem_key_var.get().strip()
        if not key:
            messagebox.showwarning("알림", "API 키를 입력해주세요.")
            return
        self._gem_status_var.set("연결 테스트 중...")
        self.update()
        ok, msg = gemini.test_connection(key)
        self._gem_status_var.set(("✅ " if ok else "❌ ") + msg)

    def _change_recording_dir(self):
        """루트 저장 폴더 변경 (v3 — 3폴더 모두 하위로 이동)"""
        d = filedialog.askdirectory(
            title="루트 저장 폴더 선택",
            initialdir=self._cfg.get("recording_dir", str(Path.home() / "Documents")))
        if d:
            self._cfg["recording_dir"] = d
            config.save_config(self._cfg)
            config.reload_paths()
            self._rec_dir_var.set(d)
            if hasattr(self, "_mp3_path_lbl"):
                self._mp3_path_lbl.config(text=str(config.MP3_SAVE_DIR))
            if hasattr(self, "_stt_path_lbl"):
                self._stt_path_lbl.config(text=str(config.STT_SAVE_DIR))
            if hasattr(self, "_sum_path_lbl"):
                self._sum_path_lbl.config(text=str(config.SUMMARY_SAVE_DIR))
            messagebox.showinfo("저장 경로 변경",
                                f"✅ 루트 경로가 변경되었습니다.\n\n"
                                f"① MP3: {config.MP3_SAVE_DIR}\n"
                                f"② STT: {config.STT_SAVE_DIR}\n"
                                f"③ 회의록: {config.SUMMARY_SAVE_DIR}")

    def _save_subdir_settings(self):
        """MP3/STT/회의록 서브폴더명 저장 (v3 — 3폴더)"""
        mp3_sub     = self._mp3_sub_var.get().strip()
        stt_sub     = self._stt_sub_var.get().strip() if hasattr(self, "_stt_sub_var") else "STT변환본"
        summary_sub = self._sum_sub_var.get().strip()
        if not mp3_sub or not stt_sub or not summary_sub:
            messagebox.showwarning("알림", "폴더명을 비워둘 수 없습니다.")
            return
        self._cfg["mp3_subdir"]     = mp3_sub
        self._cfg["audio_subdir"]   = mp3_sub   # 하위 호환
        self._cfg["stt_subdir"]     = stt_sub
        self._cfg["summary_subdir"] = summary_sub
        config.save_config(self._cfg)
        config.reload_paths()
        if hasattr(self, "_mp3_path_lbl"):
            self._mp3_path_lbl.config(text=str(config.MP3_SAVE_DIR))
        if hasattr(self, "_stt_path_lbl"):
            self._stt_path_lbl.config(text=str(config.STT_SAVE_DIR))
        if hasattr(self, "_sum_path_lbl"):
            self._sum_path_lbl.config(text=str(config.SUMMARY_SAVE_DIR))
        messagebox.showinfo("저장 완료",
                            f"✅ 폴더명이 변경되었습니다.\n\n"
                            f"① MP3: {config.MP3_SAVE_DIR}\n"
                            f"② STT: {config.STT_SAVE_DIR}\n"
                            f"③ 회의록: {config.SUMMARY_SAVE_DIR}")

    # ════════════════════════════════════════════════════
    # 유틸
    # ════════════════════════════════════════════════════
    def _card(self, parent, title: str, row: int = None):
        frame = tk.Frame(parent, bg=CARD_BG,
                         relief="flat", bd=0,
                         highlightthickness=1,
                         highlightbackground=BORDER)
        inner = tk.Frame(frame, bg=CARD_BG)
        inner.pack(fill="both", expand=True, padx=12, pady=8)
        tk.Label(inner, text=title, font=FONT_H2,
                 bg=CARD_BG, fg=TEXT).pack(anchor="w", pady=(0, 8))
        ttk.Separator(inner).pack(fill="x", pady=(0, 8))
        self._last_card = inner
        return frame

    def _fold_card(self, parent, title: str):
        """접을 수 있는 카드 — 기본은 접음. 제목을 누르면 펼친다. 내용은 self._last_card 에 담는다."""
        frame = self._card(parent, title)
        outer = self._last_card
        header, separator = outer.winfo_children()
        separator.pack_forget()
        header.pack_configure(pady=0)
        header.config(text=f"▶ {title}", cursor="hand2")
        body = tk.Frame(outer, bg=CARD_BG)

        def _toggle(_event=None):
            if body.winfo_manager():
                separator.pack_forget()
                body.pack_forget()
                header.config(text=f"▶ {title}")
            else:
                separator.pack(fill="x", pady=8)
                body.pack(fill="x")
                header.config(text=f"▼ {title}")
        header.bind("<Button-1>", _toggle)
        self._last_card = body
        return frame

    @staticmethod
    def _btn(parent, text, color, cmd, w=10):
        b = tk.Button(parent, text=text, bg=color, fg=WHITE,
                      font=FONT_BTN, width=w, relief="flat",
                      activebackground=ACCENT_DARK, activeforeground=WHITE,
                      cursor="hand2", command=cmd, pady=6)
        return b

    @staticmethod
    def _set_prog(bar, value):
        bar["value"] = value

    def _tick(self):
        if self._recorder.state in ("recording", "paused"):
            self._elapsed_var.set(self._recorder.get_elapsed_str())
            self._level_bar["value"] = self._recorder.get_level() * 100
        else:
            self._level_bar["value"] = 0
        self.after(300, self._tick)

    # ── 영역 B 메서드들 ─────────────────────────────────

    def _b_pick_stt_file(self):
        """STT 파일 선택 (*.md)"""
        path = filedialog.askopenfilename(
            title="STT 변환 파일 선택",
            filetypes=[("STT·텍스트 파일", "*.txt *.md"), ("모든 파일", "*.*")],
            initialdir=str(config.STT_SAVE_DIR)
        )
        if path:
            self._b_stt_path = path
            self._b_stt_file_var.set(Path(path).name)
            self._b_status_var.set("")

    def _b_stop_convert(self):
        """영역 B 변환 중지"""
        if hasattr(self, "_b_cancel_event") and self._b_cancel_event:
            self._b_cancel_event.set()

    def _b_convert_meeting(self):
        """영역 B: STT 파일 → 회의록 변환"""
        if not self._b_stt_path or not Path(self._b_stt_path).exists():
            messagebox.showwarning("알림", "STT 파일을 선택해주세요.")
            return

        # 요약 방식 선택 팝업
        dlg = tk.Toplevel(self)
        dlg.title("요약 방식 선택")
        dlg.resizable(False, False)
        dlg.grab_set()

        tk.Label(dlg, text="요약 방식을 선택하세요:", font=FONT_BODY,
                 bg=BG, fg=TEXT).pack(padx=20, pady=(16, 8))

        default_mode = self._cfg.get("summary_mode", "speaker")
        sum_mode_var = tk.StringVar(value=default_mode)
        frm = tk.Frame(dlg, bg=BG)
        frm.pack(padx=20, pady=4)
        for label, val in [
            ("주간회의 — 회의록 앱 파트너 주간회의록", "speaker"),
            ("다자간 협의 — 기관협의·다자간 공식회의·다자간 네트워킹", "topic"),
            ("회의록(업무) — 직전 투자심사 외부 미팅·투자업체 사후관리", "formal_md"),
            ("IR 미팅회의록 — 피투자사 IR 미팅 전문 정리", "ir_md"),
            ("강의 요약 — 학습/세미나 특화", "lecture_md"),
            ("네트워킹(티타임) — 티타임·비공식 네트워킹 대화 정리", "flow"),
            ("전화통화 메모 — 통화 내용 주제별 요약 + 질의응답", "phone"),
            ("컨퍼런스/간담회 — 다수 발표자 행사·세미나·라운드테이블", "conference"),
            ("본당/단체 회의 — 본당 상임위·단체·학교 등 부서/분과(비영리)", "org"),
            ("성당 강론 — 말씀 풀이·예화·생활 실천", "homily"),
        ]:
            if val == "org" and not self._parish:
                continue
            tk.Radiobutton(frm, text=label, variable=sum_mode_var, value=val,
                           bg=BG, font=FONT_BODY, fg=TEXT,
                           activebackground=BG).pack(anchor="w")

        confirmed = {"ok": False}
        def _ok():
            confirmed["ok"] = True
            dlg.destroy()
        def _cancel():
            dlg.destroy()

        btn_row = tk.Frame(dlg, bg=BG)
        btn_row.pack(pady=12)
        self._btn(btn_row, "변환 시작", ACCENT, _ok, w=12).pack(side="left", padx=6)
        self._btn(btn_row, "취소", TEXT_LIGHT, _cancel, w=8).pack(side="left", padx=6)
        dlg.wait_window()

        if not confirmed["ok"]:
            return

        chosen_mode = sum_mode_var.get()

        # IR 미팅 모드 선택 시 기업명 입력 (혁신의숲 API 조회용)
        chosen_company_name = ""

        # STT 텍스트 읽기
        try:
            stt_text = Path(self._b_stt_path).read_text(encoding="utf-8")
        except Exception as e:
            messagebox.showerror("오류", f"STT 파일 읽기 실패: {e}")
            return

        # STT 파일 생성시간 → 회의록 일시 기준
        _b_dt = ""
        try:
            _b_ctime = os.path.getctime(self._b_stt_path)
            _b_dt = datetime.fromtimestamp(_b_ctime).strftime("%Y년 %m월 %d일 %H:%M")
        except Exception:
            pass

        # 커스텀 프롬프트 (1회성)
        custom_inst = self._b_custom_prompt.get("1.0", "end").strip()
        # 커스텀 프롬프트 + 1회성 프롬프트 결합
        global_prompt = ""
        if self._cfg.get("custom_prompt_enabled") and self._cfg.get("custom_prompt_text"):
            global_prompt = self._cfg["custom_prompt_text"]
        combined_inst = chr(10).join(filter(None, [global_prompt, custom_inst,
                                                  self._glossary_block(), self._attendee_block()]))

        # UI 초기화
        self._b_cancel_event = threading.Event()
        self._btn_b_convert.config(state="disabled")
        self._btn_b_stop.config(state="normal")
        self._b_result_box.config(state="normal")
        self._b_result_box.delete("1.0", "end")
        self._b_result_box.config(state="disabled")
        self._b_status_var.set("요약 중...")

        mode_label_map = {
            "topic": "회의록",
            "lecture_md": "강의요약", "flow": "네트워킹(티타임)", "phone": "전화통화메모",
            "homily": "강론"
        }
        mode_label = mode_label_map.get(chosen_mode, chosen_mode)

        def _run():
            import gemini_service as gs
            import claude_service as cs

            engine = self._cfg.get("summary_engine", "gemini")
            has_chatgpt = bool(self._cfg.get("chatgpt_api_key", "").strip())
            has_claude  = bool(self._cfg.get("claude_api_key", "").strip())
            has_gemini  = bool(self._cfg.get("gemini_api_key", "").strip())

            def prog(v):
                self._b_status_var.set(f"요약 중... {v}%")

            if engine == "claude" and has_claude:
                ok, result = cs.summarize(
                    stt_text, self._cfg.get("claude_api_key"),
                    progress_cb=prog, summary_mode=chosen_mode,
                    cancel_event=self._b_cancel_event,
                    custom_instruction=combined_inst,
                    dt_override=_b_dt)
            elif engine == "chatgpt" and has_chatgpt:
                ok, result = self._summarize_with_chatgpt(
                    stt_text, self._cfg.get("chatgpt_api_key"),
                    progress_cb=prog, summary_mode=chosen_mode,
                    cancel_event=self._b_cancel_event,
                    custom_instruction=combined_inst,
                    dt_override=_b_dt)
            else:
                ok, result = gs.summarize(
                    stt_text, self._cfg.get("gemini_api_key", ""),
                    progress_cb=prog, summary_mode=chosen_mode,
                    cancel_event=self._b_cancel_event,
                    custom_instruction=combined_inst,
                    company_name=chosen_company_name,
                    dt_override=_b_dt)

            if self._b_cancel_event.is_set():
                self.after(0, lambda: self._b_status_var.set("중지되었습니다."))
                self.after(0, lambda: self._btn_b_convert.config(state="normal"))
                self.after(0, lambda: self._btn_b_stop.config(state="disabled"))
                return

            if ok:
                self.after(0, lambda r=result: self._b_on_success(
                    r, mode_label, global_prompt + custom_inst, chosen_mode))
            else:
                err = result
                self.after(0, lambda e=err: self._b_status_var.set(f"❌ 오류: {e}"))
                self.after(0, lambda: self._btn_b_convert.config(state="normal"))
                self.after(0, lambda: self._btn_b_stop.config(state="disabled"))

        threading.Thread(target=_run, daemon=True).start()

    def _b_on_success(self, summary_text: str, mode_label: str, custom_inst: str,
                      sum_mode: str = ""):
        """영역 B 변환 완료 처리"""
        # 결과 표시
        self._b_result_box.config(state="normal")
        self._b_result_box.delete("1.0", "end")
        self._b_result_box.insert("1.0", summary_text)
        self._b_result_box.config(state="disabled")
        self._btn_b_convert.config(state="normal")
        self._btn_b_stop.config(state="disabled")

        # 파일명 — 묻지 않는다
        _base = self._custom_title() or self._make_default_name(
            summary_text, mode=sum_mode or self._pipeline_sum_mode)
        if custom_inst.strip():
            _base += "_커스텀요약"
        _base = self._unique_name(_base)
        self._reset_title()
        out_dir = Path(config.SUMMARY_SAVE_DIR)
        out_path = str(out_dir / f"{_base}.{fm.text_ext('summary_ext', 'md')}")

        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            Path(out_path).write_text(summary_text, encoding="utf-8")
            self._b_status_var.set(f"✅ 저장 완료: {Path(out_path).name}")
            # DB 저장
            import database as db
            mid = db.save_meeting(
                file_name=Path(out_path).stem,
                summary_text=summary_text,
                summary_local_path=out_path,
                stt_local_path=self._b_stt_path,
                summary_mode=mode_label,
            )
            # 회의목록 갱신
            self._refresh_list()

            # Obsidian 저장 (자동 저장 ON인 경우, 다이얼로그 없이 자동 저장)
            obs_msg = ""
            if self._cfg.get("obsidian_auto_save", True):
                obs_result = self._save_obsidian_note(
                    summary_text,
                    Path(out_path).stem,
                    mode=sum_mode or self._pipeline_sum_mode,
                    confirm=False,
                )
                obs_msg = f"\n{obs_result}"
                self._b_status_var.set(
                    self._b_status_var.get() + f"  |  {obs_result}"
                )

            if messagebox.askyesno("저장 완료",
                                   f"회의록이 저장되었습니다.\n\n{out_path}{obs_msg}\n\n파일 위치를 탐색기에서 열겠습니까?"):
                fm.open_file_in_explorer(out_path)
        except Exception as e:
            messagebox.showerror("저장 오류", str(e))


# ════════════════════════════════════════════════════════
if __name__ == "__main__":
    app = App()
    app.mainloop()
