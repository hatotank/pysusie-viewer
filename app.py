#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Susie plug-in を使用した簡易画像ビューア (64bitプラグイン)

Susie 互換の 00IN Plug-in (.sph) で対応している画像ファイルを
tkinter ウィンドウ上に表示します。

依存ライブラリ:
    pip install Pillow
    pip install tkinterdnd2  # D&D を使用する場合（任意）

使い方:
    1. plugins フォルダに .sph ファイルを配置する
    2. python app.py を実行する
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import io
import os
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

# ---------------------------------------------------------------------------
# Pillow: 画像表示に必須
# ---------------------------------------------------------------------------
try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# ---------------------------------------------------------------------------
# tkinterdnd2: ドラッグ＆ドロップに使用（任意）
# ---------------------------------------------------------------------------
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    HAS_DND = False

# ===========================================================================
# Windows API 設定
# ===========================================================================
_kernel32 = ctypes.windll.kernel32

# LocalLock / LocalUnlock: HLOCAL のメモリポインタを取得・解放
# Susie SPI の仕様では LocalAlloc でメモリを確保するため Local* API を使用する
_kernel32.LocalLock.restype = ctypes.c_void_p
_kernel32.LocalLock.argtypes = [ctypes.c_void_p]
_kernel32.LocalUnlock.restype = wintypes.BOOL
_kernel32.LocalUnlock.argtypes = [ctypes.c_void_p]

# LocalFree: HLOCAL を解放
_kernel32.LocalFree.restype = ctypes.c_void_p
_kernel32.LocalFree.argtypes = [ctypes.c_void_p]

# LocalSize: HLOCAL のバイトサイズを取得
_kernel32.LocalSize.restype = ctypes.c_size_t
_kernel32.LocalSize.argtypes = [ctypes.c_void_p]


# ===========================================================================
# Windows BITMAPINFOHEADER 構造体
# ===========================================================================
class BITMAPINFOHEADER(ctypes.Structure):
    """Windows GDI の BITMAPINFOHEADER 構造体 (40 バイト)"""
    _fields_ = [
        ("biSize",          wintypes.DWORD),   # 構造体のサイズ
        ("biWidth",         wintypes.LONG),    # 画像の幅 (ピクセル)
        ("biHeight",        wintypes.LONG),    # 画像の高さ (正=下から上)
        ("biPlanes",        wintypes.WORD),    # カラープレーン数 (常に 1)
        ("biBitCount",      wintypes.WORD),    # 1 ピクセルあたりのビット数
        ("biCompression",   wintypes.DWORD),   # 圧縮タイプ
        ("biSizeImage",     wintypes.DWORD),   # ピクセルデータのサイズ
        ("biXPelsPerMeter", wintypes.LONG),    # 水平解像度 (ppm)
        ("biYPelsPerMeter", wintypes.LONG),    # 垂直解像度 (ppm)
        ("biClrUsed",       wintypes.DWORD),   # 使用カラー数
        ("biClrImportant",  wintypes.DWORD),   # 重要カラー数
    ]


# ===========================================================================
# ヘルパー関数: HGLOBAL → PIL Image 変換
# ===========================================================================
def _hglobal_to_pil_image(hbinfo: int, hbm: int) -> Image.Image | None:
    """
    Susie の GetPicture が返した HGLOBAL ペアを PIL Image に変換する。

    メモリ上に BMP ファイルを組み立てて Pillow で開くことで変換を行う。

    Args:
        hbinfo: BITMAPINFO (ヘッダ＋カラーテーブル) を保持する HGLOBAL
        hbm:    ピクセルデータを保持する HGLOBAL

    Returns:
        成功時は RGBA の PIL Image、失敗時は None
    """
    # --- BITMAPINFO データをコピー ---
    ptr_info = _kernel32.LocalLock(hbinfo)
    if not ptr_info:
        return None
    try:
        size_info = _kernel32.LocalSize(hbinfo)
        info_bytes = bytes((ctypes.c_char * size_info).from_address(ptr_info))
    finally:
        _kernel32.LocalUnlock(hbinfo)

    # --- ピクセルデータをコピー ---
    ptr_bm = _kernel32.LocalLock(hbm)
    if not ptr_bm:
        return None
    try:
        size_bm = _kernel32.LocalSize(hbm)
        bm_bytes = bytes((ctypes.c_char * size_bm).from_address(ptr_bm))
    finally:
        _kernel32.LocalUnlock(hbm)

    # --- メモリ上に BMP ファイルを構築 ---
    # BMP 構造: BITMAPFILEHEADER (14 byte) + BITMAPINFO + pixel data
    # bfOffBits はピクセルデータの開始位置 (= 14 + BITMAPINFO サイズ)
    bf_off_bits = 14 + len(info_bytes)
    bf_size = bf_off_bits + len(bm_bytes)

    # BITMAPFILEHEADER をバイト列として手動構築
    file_header = (
        b"BM"                               # bfType: BMP シグネチャ
        + bf_size.to_bytes(4, "little")     # bfSize: ファイル全体のサイズ
        + b"\x00\x00"                       # bfReserved1
        + b"\x00\x00"                       # bfReserved2
        + bf_off_bits.to_bytes(4, "little") # bfOffBits: ピクセルデータの先頭オフセット
    )

    bmp_data = file_header + info_bytes + bm_bytes

    try:
        img = Image.open(io.BytesIO(bmp_data))
        return img.convert("RGBA")
    except Exception:
        return None


# ===========================================================================
# Susie Plug-in クラス
# ===========================================================================
class SusiePlugin:
    """
    Susie 互換 00IN Plug-in (.sph) を ctypes 経由で扱うクラス。

    呼び出す SPI API:
        GetPluginInfo  - プラグイン情報・対応拡張子の取得
        IsSupported    - ファイルの対応可否チェック
        GetPicture     - 画像データの取得
    """

    def __init__(self, path: str):
        """
        Args:
            path: .sph ファイルの絶対パス
        """
        self.path = path
        self.name = Path(path).stem           # ファイル名 (拡張子なし)
        self._dll = None
        self._extensions: list[str] = []      # 対応拡張子 (例: [".jpg", ".jpeg"])
        self._description: str = ""           # ファイル形式の説明文
        self._load()

    # ------------------------------------------------------------------
    # 初期化
    # ------------------------------------------------------------------
    def _load(self):
        """DLL をロードしてプラグイン情報を取得する"""
        try:
            # SPI API は __stdcall 呼び出し規約のため WinDLL を使用する
            # cdll (__cdecl) を使うと 32bit 環境でスタック破壊が発生する
            self._dll = ctypes.WinDLL(self.path)
        except OSError as e:
            if getattr(e, "winerror", None) == 193:
                # WinError 193: アーキテクチャ不一致 (32bit プラグインを 64bit Python で読み込もうとした)
                # 32bit プラグインを使用するには 32bit Python が必要
                print(
                    f"[アーキテクチャ不一致] {Path(self.path).name}: "
                    f"32bit プラグインを 64bit Python では読み込めません。"
                    f" 32bit 版 Python をご使用ください。"
                )
            else:
                print(f"[ロード失敗] {Path(self.path).name}: {e}")
            return

        try:
            self._setup_argtypes()
            self._extensions, self._description = self._fetch_plugin_info()
        except Exception as e:
            # 必要な関数が見つからない、または呼び出しに失敗した場合はスキップ
            print(f"Failed to initialize plugin {self.path}: {e}")
            self._dll = None

    def _setup_argtypes(self):
        """各 SPI API 関数の引数型と戻り値型を登録する"""
        # int GetPluginInfo(int infono, LPSTR buf, int buflen)
        self._dll.GetPluginInfo.restype = ctypes.c_int
        self._dll.GetPluginInfo.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
        ]

        # int IsSupported(LPSTR filename, DWORD dw)
        # filename: ファイルのパス (フルパス推奨)
        # dw: 上位ワードが非0のとき → ファイル先頭 2KB バッファへのポインタ
        #     上位ワードが 0 のとき → ファイルハンドル (現在は使用禁止)
        # バッファポインタはアドレス値なので c_void_p で渡す
        self._dll.IsSupported.restype = ctypes.c_int
        self._dll.IsSupported.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
        ]

        # int GetPicture(LPSTR buf, LONG len, UINT flag,
        #                HANDLE *pHBInfo, HANDLE *pHBm,
        #                FARPROC lpPrgressCallback, LONG lData)
        self._dll.GetPicture.restype = ctypes.c_int
        self._dll.GetPicture.argtypes = [
            ctypes.c_char_p,                     # buf: ファイル名 (flag=1 の場合)
            ctypes.c_long,                       # len: ファイル名モードでは 0
            ctypes.c_uint,                       # flag: 0x0001 = ファイル名モード
            ctypes.POINTER(ctypes.c_void_p),     # pHBInfo: BITMAPINFO の HGLOBAL
            ctypes.POINTER(ctypes.c_void_p),     # pHBm: ピクセルデータの HGLOBAL
            ctypes.c_void_p,                     # lpPrgressCallback: NULL
            ctypes.c_long,                       # lData
        ]

    def _fetch_plugin_info(self) -> tuple[list[str], str]:
        """
        GetPluginInfo を呼び出して対応拡張子と説明文を取得する。

        SPI 仕様:
          infono=0    : APIバージョン ("00IN" = 画像展開プラグイン)
          infono=1    : プラグイン名・バージョン・Copyright
          infono=2n   (n≧1): 対応拡張子フィルタ (例: "*.jpg;*.jpeg")
          infono=2n+1 (n≧1): ファイル形式の説明文 (例: "JPEG File")
        戻り値が 0 になるまで n を増やして全エントリを読み取る。

        Returns:
            (拡張子リスト, 最初のファイル形式説明文) のタプル
        """
        buf = ctypes.create_string_buffer(256)
        extensions: list[str] = []
        description: str = ""

        # infono=0: APIバージョンを確認して 00IN (画像展開) プラグインか検証する
        ret = self._dll.GetPluginInfo(0, buf, 256)
        if ret > 0:
            plugin_type = buf.value.decode("mbcs", errors="ignore")
            if not plugin_type.startswith("00IN"):
                # 00AM (アーカイブ) など 00IN 以外のプラグインは対象外
                return extensions, description

        # infono=2n (n=1,2,...) を順に読み、戻り値が 0 になったら終了
        n = 1
        while True:
            # 拡張子フィルタを取得 (infono = 2n)
            ret = self._dll.GetPluginInfo(2 * n, buf, 256)
            if ret == 0:
                break  # これ以上のエントリはない

            raw = buf.value.decode("mbcs", errors="ignore")
            for part in raw.split(";"):
                # "*.jpg" → ".jpg" に正規化し、重複を除外
                ext = part.strip().lstrip("*").lower()
                if ext and ext not in extensions:
                    extensions.append(ext)

            # ファイル形式の説明文を取得 (infono = 2n+1)。最初の説明文のみ保存
            if not description:
                ret = self._dll.GetPluginInfo(2 * n + 1, buf, 256)
                if ret > 0:
                    description = buf.value.decode("mbcs", errors="ignore")

            n += 1

        return extensions, description

    # ------------------------------------------------------------------
    # プロパティ
    # ------------------------------------------------------------------
    @property
    def extensions(self) -> list[str]:
        """対応拡張子のリスト (例: [".jpg", ".jpeg"])"""
        return self._extensions

    @property
    def description(self) -> str:
        """ファイル形式の説明文"""
        return self._description

    @property
    def is_loaded(self) -> bool:
        """DLL が正常にロードされているか"""
        return self._dll is not None

    # ------------------------------------------------------------------
    # SPI API 呼び出し
    # ------------------------------------------------------------------
    def is_supported(self, filepath: str) -> bool:
        """
        指定ファイルがこのプラグインで処理できるか確認する。

        ファイルの先頭 2KB とファイル名を渡して IsSupported を呼び出す。

        Args:
            filepath: 確認対象のファイルパス

        Returns:
            対応している場合 True
        """
        if not self._dll:
            return False
        try:
            # ファイル先頭 2048 バイトを読み込んでバッファに渡す
            with open(filepath, "rb") as f:
                header_data = f.read(2048)
            buf = ctypes.create_string_buffer(header_data, 2048)
            ret = self._dll.IsSupported(
                filepath.encode("mbcs"),
                buf,
            )
            return ret != 0
        except Exception:
            return False

    def get_picture(self, filepath: str) -> Image.Image | None:
        """
        GetPicture を呼び出して画像を PIL Image として返す。

        Susie から返された HGLOBAL (BITMAPINFO + ピクセルデータ) を
        _hglobal_to_pil_image で変換する。

        Args:
            filepath: 読み込む画像ファイルのパス

        Returns:
            成功時は RGBA の PIL Image、失敗時は None
        """
        if not self._dll:
            return None

        # HGLOBAL ハンドルを受け取るための変数
        hbinfo = ctypes.c_void_p(0)
        hbm = ctypes.c_void_p(0)

        try:
            # flag=0x0000: ディスクファイルモード (SSS=000)
            # buf にファイルパスを渡し、len には読み込み開始オフセット 0 を渡す
            # ※ flag=0x0001 は「メモリイメージモード」なので誤り
            ret = self._dll.GetPicture(
                filepath.encode("mbcs"),
                0,          # len: ディスクファイルモードでは読み込み開始オフセット (通常 0)
                0x0000,     # flag: SSS=000 = ディスクファイルモード
                ctypes.byref(hbinfo),
                ctypes.byref(hbm),
                None,       # プログレスコールバックなし
                0,
            )
            if ret != 0:
                # 戻り値が 0 以外はエラー
                return None
            if not hbinfo.value or not hbm.value:
                return None

            return _hglobal_to_pil_image(hbinfo.value, hbm.value)

        except Exception:
            return None

        finally:
            # GetPicture が LocalAlloc で確保した HLOCAL は呼び出し側で LocalFree する
            if hbinfo.value:
                _kernel32.LocalFree(hbinfo.value)
            if hbm.value:
                _kernel32.LocalFree(hbm.value)


# ===========================================================================
# Susie Plug-in マネージャー
# ===========================================================================
class SusiePluginManager:
    """
    plugins ディレクトリ内の .sph ファイルを一括管理するクラス。

    デフォルトでは実行ファイルと同ディレクトリの "plugins" フォルダを参照する。
    """

    def __init__(self, plugin_dir: str | None = None):
        """
        Args:
            plugin_dir: .sph ファイルが格納されたディレクトリのパス。
                        None の場合は実行ファイルと同ディレクトリの "plugins" を使用。
        """
        self._plugins: list[SusiePlugin] = []

        if plugin_dir is None:
            # sys.argv[0] は実行スクリプトのパスなので、その親ディレクトリを基準にする
            base_dir = Path(sys.argv[0]).resolve().parent
            plugin_dir = str(base_dir / "plugins")

        self.plugin_dir = plugin_dir
        self._load_all()

    def _load_all(self):
        """plugin_dir 内のすべての .sph ファイルをロードする"""
        plugin_path = Path(self.plugin_dir)
        print(f"Loading Susie plug-ins from: {plugin_path}")
        if not plugin_path.exists():
            # plugins フォルダが存在しない場合は静かにスキップ
            return

        arch_mismatch_count = 0
        for spi_path in sorted(plugin_path.glob("*.sph")):
            # SPI 命名規則: "ax" で始まるものはアーカイブプラグイン (00AM) なのでスキップ
            # 対象は "if" で始まる画像プラグイン (00IN) だが、名前に依存しすぎないよう
            # ここでは明確な "ax" プレフィックスのみ除外し、後段の GetPluginInfo でも確認する
            if spi_path.stem.lower().startswith("ax"):
                print(f"  [スキップ] {spi_path.name}: アーカイブプラグイン (00AM) は非対応")
                continue

            plugin = SusiePlugin(str(spi_path))
            if not plugin.is_loaded:
                # _load 内で winerror=193 を検出済みの場合はカウント
                arch_mismatch_count += 1
                continue

            # ロードに成功し、かつ対応拡張子が取得できたものだけ登録
            if plugin.extensions:
                print(f"  [OK] {plugin.name}: {plugin.extensions} ({plugin.description})")
                self._plugins.append(plugin)
            else:
                print(f"  [スキップ] {plugin.name}: 対応拡張子なし (00IN 以外の可能性)")

        if arch_mismatch_count > 0:
            print(
                f"\n  ※ {arch_mismatch_count} 個のプラグインがアーキテクチャ不一致でロードできませんでした。"
                f"\n  ※ 32bit プラグインを使用するには 32bit 版 Python (python.org で入手可) が必要です。"
            )

    @property
    def plugins(self) -> list[SusiePlugin]:
        """ロード済みプラグインのリスト"""
        return self._plugins

    def find_plugin_for(self, filepath: str) -> SusiePlugin | None:
        """
        指定ファイルを処理できるプラグインを探して返す。

        プラグインリストを順に IsSupported でチェックし、
        最初にマッチしたものを返す。

        Args:
            filepath: 対象ファイルのパス

        Returns:
            対応プラグインが見つかった場合はそのインスタンス、なければ None
        """
        for plugin in self._plugins:
            if plugin.is_supported(filepath):
                return plugin
        return None

    def build_file_dialog_filter(self) -> list[tuple[str, str]]:
        """
        tkinter ファイルダイアログ用のフィルタリストを生成する。

        Returns:
            [(説明文, "*.ext1 *.ext2"), ...] 形式のリスト。
            先頭に全対応拡張子をまとめたフィルタ、末尾に "すべてのファイル" を追加する。
        """
        filters: list[tuple[str, str]] = []
        all_exts: list[str] = []

        for plugin in self._plugins:
            if not plugin.extensions:
                continue
            # 拡張子をスペース区切りのパターン文字列に変換 (例: "*.jpg *.jpeg")
            pattern = " ".join(f"*{ext}" for ext in plugin.extensions)
            label = plugin.description if plugin.description else plugin.name
            filters.append((label, pattern))
            all_exts.extend(plugin.extensions)

        # 先頭に全対応拡張子をまとめたフィルタを追加
        if all_exts:
            all_pattern = " ".join(f"*{ext}" for ext in all_exts)
            filters.insert(0, ("対応画像ファイル", all_pattern))

        # 末尾に "すべてのファイル" を追加
        filters.append(("すべてのファイル", "*.*"))
        return filters


# ===========================================================================
# メインウィンドウ
# ===========================================================================
# D&D サポートの有無に応じて基底クラスを切り替える
if HAS_DND:
    _BaseWindow: type = TkinterDnD.Tk
else:
    _BaseWindow = tk.Tk


class ImageViewer(_BaseWindow):
    """
    メインウィンドウクラス。

    Susie Plug-in を通じて画像を読み込み、
    アスペクト比を維持しながらキャンバスに表示する。
    """

    TITLE = "Susie 画像ビューア"
    DEFAULT_WIDTH = 800
    DEFAULT_HEIGHT = 600
    BG_COLOR = "#2b2b2b"    # キャンバス背景色
    TEXT_COLOR = "#888888"  # プレースホルダーテキスト色

    def __init__(self, plugin_manager: SusiePluginManager):
        super().__init__()
        self._plugin_manager = plugin_manager
        self._current_image: Image.Image | None = None    # 読み込み済み PIL Image
        self._photo_image: ImageTk.PhotoImage | None = None  # tkinter 表示用

        self._setup_window()
        self._setup_menu()
        self._setup_canvas()

        if HAS_DND:
            self._setup_dnd()

        # 起動時にプラグインが 1 つもない場合は警告ダイアログを表示
        if not plugin_manager.plugins:
            self.after(
                100,
                lambda: messagebox.showwarning(
                    "プラグインが見つかりません",
                    f"Susie plug-in が見つかりませんでした。\n\n"
                    f"以下のフォルダに .sph ファイルを配置してください:\n"
                    f"{plugin_manager.plugin_dir}",
                ),
            )

    # ------------------------------------------------------------------
    # セットアップ
    # ------------------------------------------------------------------
    def _setup_window(self):
        """ウィンドウの基本設定を行う"""
        self.title(self.TITLE)
        self.geometry(f"{self.DEFAULT_WIDTH}x{self.DEFAULT_HEIGHT}")
        self.minsize(320, 240)

    def _setup_menu(self):
        """メニューバーを構築する（ファイル読み込み・終了）"""
        menubar = tk.Menu(self)

        # ファイルメニュー
        file_menu = tk.Menu(menubar, tearoff=False)
        file_menu.add_command(
            label="ファイル読み込み",
            command=self._open_file,
            accelerator="Ctrl+O",
        )
        file_menu.add_separator()
        file_menu.add_command(
            label="終了",
            command=self.quit,
            accelerator="Ctrl+Q",
        )
        menubar.add_cascade(label="ファイル", menu=file_menu)
        self.config(menu=menubar)

        # キーボードショートカットをバインド
        self.bind_all("<Control-o>", lambda _e: self._open_file())
        self.bind_all("<Control-q>", lambda _e: self.quit())

    def _setup_canvas(self):
        """画像表示用キャンバスを設定する"""
        self._canvas = tk.Canvas(self, bg=self.BG_COLOR, highlightthickness=0)
        self._canvas.pack(fill=tk.BOTH, expand=True)

        # ウィンドウリサイズ時のハンドラを登録
        self._canvas.bind("<Configure>", self._on_resize)

        # 初期表示: プレースホルダーテキスト
        self._draw_placeholder()

    def _setup_dnd(self):
        """ドラッグ＆ドロップターゲットとしてキャンバスを登録する"""
        self._canvas.drop_target_register(DND_FILES)
        self._canvas.dnd_bind("<<Drop>>", self._on_drop)

    # ------------------------------------------------------------------
    # イベントハンドラ
    # ------------------------------------------------------------------
    def _on_resize(self, event: tk.Event):
        """キャンバスリサイズ時の処理"""
        if self._current_image is not None:
            # 画像が読み込まれている場合は再レンダリング
            self._render_image()
        else:
            # プレースホルダーをキャンバス中央に再配置
            self._canvas.coords("placeholder", event.width // 2, event.height // 2)

    def _on_drop(self, event) -> None:
        """ファイルがドロップされた時の処理"""
        # tkinterdnd2 はスペースを含むパスを波括弧で囲む場合がある
        raw = event.data.strip()
        if raw.startswith("{") and raw.endswith("}"):
            raw = raw[1:-1]
        self._load_image(raw)

    def _open_file(self) -> None:
        """ファイル選択ダイアログを表示して画像を読み込む"""
        filetypes = self._plugin_manager.build_file_dialog_filter()
        filepath = filedialog.askopenfilename(
            title="画像ファイルを開く",
            filetypes=filetypes,
        )
        if filepath:
            self._load_image(filepath)

    # ------------------------------------------------------------------
    # 画像読み込み・表示
    # ------------------------------------------------------------------
    def _load_image(self, filepath: str) -> None:
        """
        指定パスの画像をプラグイン経由で読み込み、表示する。

        Args:
            filepath: 読み込む画像ファイルのパス
        """
        filepath = os.path.normpath(filepath)

        if not os.path.isfile(filepath):
            messagebox.showerror("エラー", f"ファイルが見つかりません:\n{filepath}")
            return

        # 対応プラグインを検索
        plugin = self._plugin_manager.find_plugin_for(filepath)
        if plugin is None:
            messagebox.showerror(
                "エラー",
                "このファイルに対応する Susie plug-in が見つかりません。\n"
                "対応プラグインを plugins フォルダに配置してください。",
            )
            return

        # プラグイン経由で画像を読み込む
        image = plugin.get_picture(filepath)
        if image is None:
            messagebox.showerror(
                "エラー",
                "画像の読み込みに失敗しました。\n"
                "ファイルが破損しているか、対応していない形式の可能性があります。",
            )
            return

        # 読み込み成功: 状態を更新してキャンバスに描画
        self._current_image = image
        self.title(f"{self.TITLE} - {Path(filepath).name}")
        self._render_image()

    def _render_image(self) -> None:
        """
        現在の画像をキャンバスサイズに合わせてレンダリングする。

        アスペクト比を維持しながら、キャンバス全体に収まる
        最大サイズにスケーリングして中央に表示する。
        """
        if self._current_image is None:
            return

        canvas_w = self._canvas.winfo_width()
        canvas_h = self._canvas.winfo_height()

        # キャンバスがまだ描画されていない場合は少し待ってから再試行
        if canvas_w <= 1 or canvas_h <= 1:
            self.after(50, self._render_image)
            return

        img_w, img_h = self._current_image.size

        # アスペクト比を維持したまま、キャンバスに収まるスケールを計算
        scale = min(canvas_w / img_w, canvas_h / img_h)
        new_w = max(1, int(img_w * scale))
        new_h = max(1, int(img_h * scale))

        # LANCZOS フィルタでリサイズして tkinter PhotoImage に変換
        resized = self._current_image.resize((new_w, new_h), Image.LANCZOS)
        self._photo_image = ImageTk.PhotoImage(resized)

        # キャンバス上の既存コンテンツを削除して新しい画像を描画
        self._canvas.delete("all")
        self._canvas.create_image(
            canvas_w // 2,
            canvas_h // 2,
            anchor=tk.CENTER,
            image=self._photo_image,
            tags="image",
        )

    def _draw_placeholder(self) -> None:
        """起動直後に表示するプレースホルダーテキストを描画する"""
        if HAS_DND:
            text = "ファイルを開くか、ここへファイルをドロップしてください"
        else:
            text = "ファイルメニューから画像ファイルを開いてください"

        self._canvas.create_text(
            self.DEFAULT_WIDTH // 2,
            self.DEFAULT_HEIGHT // 2,
            text=text,
            fill=self.TEXT_COLOR,
            font=("メイリオ", 14),
            justify=tk.CENTER,
            tags="placeholder",
        )


# ===========================================================================
# エントリーポイント
# ===========================================================================
def main() -> None:
    """アプリケーションのエントリーポイント"""
    # Pillow がないと画像表示ができないため、起動前に確認する
    if not HAS_PIL:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "依存ライブラリが不足しています",
            "Pillow がインストールされていません。\n"
            "以下のコマンドを実行してから再起動してください:\n\n"
            "    pip install Pillow",
        )
        root.destroy()
        return

    plugin_manager = SusiePluginManager()
    app = ImageViewer(plugin_manager)
    app.mainloop()


if __name__ == "__main__":
    main()
