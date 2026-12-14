"""Pure layout and widget builders for MainWindow shell, toolbar, workspace tables, inspector, and status bar."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from .. import __version__ as APP_VERSION
from ..config import resolve_app_icon_path
from ..models import GD_QUALITY_OPTIONS, LyricsStyle
from .icons import load_rounded_icon_pixmap
from .lyrics_preview import DualModeLyricsView
from .quota_widgets import ApiQuotaCapsule, MultiStageProgressBar, SearchModeCapsuleBar
from .widgets import (
    AutoFitTableColumns,
    ClipDrawerFrame,
    FilterPillBar,
    LyricOffsetSpinBox,
    MarqueeTitleButton,
    NavSidebarButton,
    QualityBadgeButton,
    RoundedProgressBar,
    RoundedSlider,
    SafeComboBox,
    SearchBox,
    TableWithEmptyState,
    TaskProgressDelegate,
    TwoLineItemDelegate,
)

SUPPORTED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
NAV_EXPANDED_WIDTH = 240
NAV_COLLAPSED_WIDTH = 76
BRAND_SLOT_WIDTH = NAV_EXPANDED_WIDTH - NAV_COLLAPSED_WIDTH
TOOLBAR_SEARCH_WIDTH = 200


class _WindowBuilderMixin:
    """Widget construction methods shared by MainWindow."""

    def _make_brand_badge(self) -> tuple[QWidget, QLabel, QLabel]:
        """Build single persistent [24x24 rounded App Icon] + 'Music Toolbox' overlay (zero flicker on sidebar slide)."""
        wrap = QWidget()
        wrap.setObjectName("BrandOverlay")
        wrap.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row = QHBoxLayout(wrap)
        row.setContentsMargins(6, 0, 6, 0)
        row.setSpacing(8)

        logo_lbl = QLabel()
        logo_lbl.setFixedSize(24, 24)
        logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo_path = resolve_app_icon_path()
        if logo_path is not None:
            pm = load_rounded_icon_pixmap(logo_path, size=24, radius=6)
            if not pm.isNull():
                logo_lbl.setPixmap(pm)

        title_lbl = QLabel("Music Toolbox")
        title_lbl.setObjectName("AppBrandTitle")
        title_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        row.addWidget(logo_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(title_lbl, 1, Qt.AlignmentFlag.AlignVCenter)
        return wrap, logo_lbl, title_lbl

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        shell_vbox = QVBoxLayout(central)
        shell_vbox.setContentsMargins(0, 0, 0, 0)
        shell_vbox.setSpacing(0)

        body_hbox = QHBoxLayout()
        body_hbox.setContentsMargins(0, 0, 0, 0)
        body_hbox.setSpacing(0)
        body_hbox.addWidget(self._build_nav_sidebar())

        right_col = QWidget()
        right_col.setObjectName("ToolbarPage")
        right_vbox = QVBoxLayout(right_col)
        right_vbox.setContentsMargins(0, 0, 0, 0)
        right_vbox.setSpacing(0)
        right_vbox.addWidget(self._build_top_toolbar())

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.addWidget(self._build_workspace_panes())
        self.main_splitter.addWidget(self._build_inspector_pane())
        self.main_splitter.setStretchFactor(0, 1)
        self.main_splitter.setStretchFactor(1, 0)
        self.main_splitter.setSizes([560, self._saved_inspector_width])
        self.main_splitter.splitterMoved.connect(self._on_splitter_moved)

        right_vbox.addWidget(self.main_splitter, 1)
        body_hbox.addWidget(right_col, 1)

        shell_vbox.addLayout(body_hbox, 1)
        shell_vbox.addWidget(self._build_status_bar())

        # Single persistent brand overlay pinned at x=NAV_COLLAPSED_WIDTH so it never hides or flickers during sidebar slide
        self.brand_header_wrap, self.nav_logo_label, self.brand_title_label = self._make_brand_badge()
        self.brand_header_wrap.setParent(central)
        self.brand_header_wrap.setGeometry(NAV_COLLAPSED_WIDTH, 0, BRAND_SLOT_WIDTH, 48)
        self.brand_header_wrap.raise_()
        self.brand_header_wrap.show()

        self._apply_sidebar_state()
        self._sync_gd_source_and_quality_controls()
        self._sync_style_combo_to_settings()
        self._sync_offset_controls()

    def _build_nav_sidebar(self) -> QFrame:
        self.nav_sidebar = QFrame()
        self.nav_sidebar.setObjectName("NavSidebar")
        outer_vbox = QVBoxLayout(self.nav_sidebar)
        outer_vbox.setContentsMargins(0, 0, 0, 0)
        outer_vbox.setSpacing(0)

        # Full-height sidebar top header (48px, no bottom divider inside sidebar)
        side_header = QWidget()
        side_header.setObjectName("ToolbarPage")
        side_header.setFixedHeight(48)
        sh_row = QHBoxLayout(side_header)
        sh_row.setContentsMargins(0, 0, 0, 0)
        sh_row.setSpacing(0)

        toggle_slot = QWidget()
        toggle_slot.setObjectName("ToolbarPage")
        toggle_slot.setFixedWidth(NAV_COLLAPSED_WIDTH - 1)
        ts_row = QHBoxLayout(toggle_slot)
        ts_row.setContentsMargins(0, 0, 0, 0)
        ts_row.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.sidebar_toggle_btn = QPushButton()
        self.sidebar_toggle_btn.setObjectName("IconToolBtn")
        self.sidebar_toggle_btn.setProperty("iconOnly", "true")
        self.sidebar_toggle_btn.setProperty("large", "true")
        self.sidebar_toggle_btn.setFixedSize(36, 36)
        self.sidebar_toggle_btn.setIconSize(QSize(20, 20))
        self.sidebar_toggle_btn.setCheckable(True)
        self.sidebar_toggle_btn.setChecked(self._sidebar_expanded)
        self.sidebar_toggle_btn.setToolTip("切換側欄 · Ctrl+B")
        self.sidebar_toggle_btn.setAccessibleName("收合或展開導覽側欄")
        self.sidebar_toggle_btn.clicked.connect(self.toggle_sidebar)
        ts_row.addWidget(self.sidebar_toggle_btn)

        sh_row.addWidget(toggle_slot)
        sh_row.addStretch(1)
        outer_vbox.addWidget(side_header)

        side_nav_wrap = QWidget()
        side_nav_wrap.setObjectName("ToolbarPage")
        self._side_vbox = QVBoxLayout(side_nav_wrap)
        self._side_vbox.setContentsMargins(8, 4, 8, 12)
        self._side_vbox.setSpacing(4)
        side_vbox = self._side_vbox

        self.gd_mode_btn = NavSidebarButton("線上搜尋", "search", tooltip="線上搜尋 · Ctrl+1")
        self.gd_mode_btn.setChecked(True)
        self.local_mode_btn = NavSidebarButton("本地補全", "music", tooltip="本地補全 · Ctrl+2")
        self.batch_mode_btn = NavSidebarButton("批次補全", "folder", tooltip="批次補全 · Ctrl+3")
        self.queue_mode_btn = NavSidebarButton("下載佇列", "queue", tooltip="下載佇列 · Ctrl+4")

        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        for btn, mode in (
            (self.gd_mode_btn, "gd"),
            (self.local_mode_btn, "local"),
            (self.batch_mode_btn, "batch"),
            (self.queue_mode_btn, "queue"),
        ):
            self.mode_group.addButton(btn)
            btn.clicked.connect(lambda _c=False, m=mode: self.set_mode(m))
            side_vbox.addWidget(btn)

        side_vbox.addStretch(1)

        self.settings_btn = NavSidebarButton("設定", "settings", checkable=False, tooltip="設定 · Ctrl+,")
        self.settings_btn.clicked.connect(self._open_settings)

        side_vbox.addWidget(self.settings_btn)
        outer_vbox.addWidget(side_nav_wrap, 1)

        self._nav_buttons = (
            self.gd_mode_btn,
            self.local_mode_btn,
            self.batch_mode_btn,
            self.queue_mode_btn,
            self.settings_btn,
        )
        return self.nav_sidebar

    def _build_top_toolbar(self) -> QFrame:
        self.top_toolbar = QFrame()
        self.top_toolbar.setObjectName("TopToolbar")
        self.top_toolbar.setFixedHeight(48)
        tb_row = QHBoxLayout(self.top_toolbar)
        tb_row.setContentsMargins(0, 0, 12, 0)
        tb_row.setSpacing(0)

        # Reserves exact space behind the persistent brand_header_wrap when sidebar is collapsed
        # so the fixed search box never shifts horizontally during expand/collapse.
        self.toolbar_brand_slot = QWidget()
        self.toolbar_brand_slot.setObjectName("ToolbarPage")
        self.toolbar_brand_slot.setFixedWidth(0)
        tb_row.addWidget(self.toolbar_brand_slot)

        tb_content = QWidget()
        tb_content.setObjectName("ToolbarPage")
        content_row = QHBoxLayout(tb_content)
        content_row.setContentsMargins(12, 8, 0, 8)
        content_row.setSpacing(6)

        self.mode_stack = QStackedWidget()
        self.mode_stack.setObjectName("ToolbarStack")
        self.mode_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        # Page 0: GD search — fixed-position search bar + source switcher + primary Search CTA + pure-icon retry
        gd_page = self._make_toolbar_page()
        gd_row = gd_page.layout()
        assert isinstance(gd_row, QHBoxLayout)
        self.gd_search_box = SearchBox(
            "搜尋歌曲",
            accessible_name="搜尋歌曲關鍵字",
            min_width=TOOLBAR_SEARCH_WIDTH,
            max_width=TOOLBAR_SEARCH_WIDTH,
        )
        self.search_input = self.gd_search_box.edit
        self.search_input.returnPressed.connect(self.trigger_search)
        self.gd_search_box.icon_btn.clicked.connect(self.trigger_search)

        self.source_combo = SafeComboBox()
        self.source_combo.setAccessibleName("選擇 GD 搜尋音源")
        self.source_combo.addItem("智慧擇優", "auto")
        self.source_combo.addItem("JOOX", "joox")
        self.source_combo.addItem("網易雲", "netease")
        self.source_combo.activated.connect(self._on_gd_source_combo_activated)

        self.gd_quality_combo = SafeComboBox()
        self.gd_quality_combo.setAccessibleName("選擇 GD 音質")
        self.gd_quality_combo.setToolTip("目標音質")
        for br_val, _full_lbl, short_lbl in GD_QUALITY_OPTIONS:
            self.gd_quality_combo.addItem(short_lbl, br_val)
        self.gd_quality_combo.currentIndexChanged.connect(self._on_gd_quality_combo_changed)

        self.search_btn = QPushButton("搜尋")
        self.search_btn.setObjectName("PrimaryButton")
        self.search_btn.clicked.connect(self.trigger_search)

        self.gd_retry_btn = QPushButton()
        self.gd_retry_btn.setObjectName("IconToolBtn")
        self.gd_retry_btn.setProperty("iconOnly", "true")
        self.gd_retry_btn.setFixedSize(32, 32)
        self.gd_retry_btn.setIconSize(QSize(16, 16))
        self.gd_retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.gd_retry_btn.setToolTip("重新搜尋")
        self.gd_retry_btn.setAccessibleName("重新搜尋")
        self.gd_retry_btn.setEnabled(False)
        self.gd_retry_btn.clicked.connect(self._retry_gd_search)

        gd_row.addWidget(self.gd_search_box)
        gd_row.addWidget(self.source_combo)
        gd_row.addWidget(self.gd_quality_combo)
        gd_row.addWidget(self._make_toolbar_sep())
        gd_row.addWidget(self.search_btn)
        gd_row.addWidget(self.gd_retry_btn)
        gd_row.addStretch(1)
        self.mode_stack.addWidget(gd_page)

        # Page 1: Local audio repair — fixed-position rematch search + file picker + pure-icon retry + active file badge
        local_page = self._make_toolbar_page()
        local_row = local_page.layout()
        assert isinstance(local_row, QHBoxLayout)
        self.local_search_box = SearchBox(
            "搜尋匹配",
            accessible_name="搜尋匹配歌曲關鍵字",
            min_width=TOOLBAR_SEARCH_WIDTH,
            max_width=TOOLBAR_SEARCH_WIDTH,
        )
        self.local_search_input = self.local_search_box.edit
        self.local_search_btn = self.local_search_box.icon_btn
        self.local_search_input.returnPressed.connect(self.trigger_search)
        self.local_search_btn.clicked.connect(self.trigger_search)

        self.pick_local_btn = QPushButton("選擇音檔")
        self.pick_local_btn.setObjectName("PrimaryButton")
        self.pick_local_btn.clicked.connect(self._pick_local_file)

        self.local_retry_btn = QPushButton()
        self.local_retry_btn.setObjectName("IconToolBtn")
        self.local_retry_btn.setProperty("iconOnly", "true")
        self.local_retry_btn.setFixedSize(32, 32)
        self.local_retry_btn.setIconSize(QSize(16, 16))
        self.local_retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.local_retry_btn.setToolTip("重新匹配")
        self.local_retry_btn.setAccessibleName("重新匹配本地音檔")
        self.local_retry_btn.setEnabled(False)
        self.local_retry_btn.clicked.connect(self._retry_local_match)

        self.local_file_label = QLabel("")
        self.local_file_label.setObjectName("LocalFileBadge")
        self.local_file_label.setMaximumWidth(360)
        self.local_file_label.setVisible(False)

        local_row.addWidget(self.local_search_box)
        local_row.addWidget(self._make_toolbar_sep())
        local_row.addWidget(self.pick_local_btn)
        local_row.addWidget(self.local_retry_btn)
        local_row.addWidget(self.local_file_label)
        local_row.addStretch(1)
        self.mode_stack.addWidget(local_page)

        # Page 2: Batch folder — static filter input + primary folder picker + uniform secondary actions
        batch_page = self._make_toolbar_page()
        batch_row = batch_page.layout()
        assert isinstance(batch_row, QHBoxLayout)
        batch_row.setSpacing(6)
        self.batch_search_box = SearchBox(
            "篩選音檔",
            accessible_name="篩選批次清單",
            filter_mode=True,
            min_width=TOOLBAR_SEARCH_WIDTH,
            max_width=TOOLBAR_SEARCH_WIDTH,
        )
        self.batch_filter_input = self.batch_search_box.edit
        self.batch_filter_input.textChanged.connect(lambda _txt: self.apply_sidebar_filter(self._batch_filter))

        self.pick_folder_btn = QPushButton("選擇資料夾")
        self.pick_folder_btn.setObjectName("PrimaryButton")
        self.pick_folder_btn.clicked.connect(self._pick_batch_folder)

        self.batch_match_btn = QPushButton("自動匹配")
        self.batch_match_btn.setObjectName("IconToolBtn")
        self.batch_match_btn.setMinimumWidth(92)
        self.batch_match_btn.setEnabled(False)
        self.batch_match_btn.clicked.connect(self._trigger_batch_match)

        self.batch_retry_failed_btn = QPushButton("重試失敗")
        self.batch_retry_failed_btn.setObjectName("IconToolBtn")
        self.batch_retry_failed_btn.setEnabled(False)
        self.batch_retry_failed_btn.clicked.connect(self._trigger_batch_retry_failed)

        self.batch_select_all_btn = QPushButton("全選")
        self.batch_select_all_btn.setObjectName("IconToolBtn")
        self.batch_select_all_btn.setCheckable(True)
        self.batch_select_all_btn.setToolTip("全選／取消全選")
        self.batch_select_all_btn.clicked.connect(self._toggle_batch_select_all)

        self.batch_recursive_cb = QCheckBox("子資料夾")
        self.batch_recursive_cb.setToolTip("包含子資料夾")
        self.batch_recursive_cb.toggled.connect(self._rescan_batch_folder)

        batch_row.addWidget(self.batch_search_box)
        batch_row.addWidget(self._make_toolbar_sep())
        batch_row.addWidget(self.pick_folder_btn)
        batch_row.addWidget(self.batch_match_btn)
        batch_row.addWidget(self.batch_retry_failed_btn)
        batch_row.addWidget(self.batch_select_all_btn)
        batch_row.addWidget(self._make_toolbar_sep())
        batch_row.addWidget(self.batch_recursive_cb)
        batch_row.addStretch(1)
        self.mode_stack.addWidget(batch_page)

        # Page 3: Queue manager — static filter input + primary add CTA + secondary list management
        queue_page = self._make_toolbar_page()
        queue_row = queue_page.layout()
        assert isinstance(queue_row, QHBoxLayout)
        self.queue_search_box = SearchBox(
            "篩選任務",
            accessible_name="篩選下載任務",
            filter_mode=True,
            min_width=TOOLBAR_SEARCH_WIDTH,
            max_width=TOOLBAR_SEARCH_WIDTH,
        )
        self.queue_filter_input = self.queue_search_box.edit
        self.queue_filter_input.textChanged.connect(lambda _txt: self.apply_sidebar_filter(self._queue_filter))

        self.queue_new_btn = QPushButton("新增下載")
        self.queue_new_btn.setObjectName("PrimaryButton")
        self.queue_new_btn.clicked.connect(self._jump_to_new_search)

        self.queue_clear_done_btn = QPushButton("清除完成")
        self.queue_clear_done_btn.setObjectName("IconToolBtn")
        self.queue_clear_done_btn.clicked.connect(self._clear_completed_gd_queue)

        self.queue_clear_all_btn = QPushButton("清空佇列")
        self.queue_clear_all_btn.setObjectName("IconToolBtn")
        self.queue_clear_all_btn.setProperty("danger", "true")
        self.queue_clear_all_btn.clicked.connect(self._confirm_clear_gd_queue)

        queue_row.addWidget(self.queue_search_box)
        queue_row.addWidget(self._make_toolbar_sep())
        queue_row.addWidget(self.queue_new_btn)
        queue_row.addWidget(self.queue_clear_done_btn)
        queue_row.addWidget(self.queue_clear_all_btn)
        queue_row.addStretch(1)
        self.mode_stack.addWidget(queue_page)

        self.view_toggle_btn = QPushButton()
        self.view_toggle_btn.setObjectName("IconToolBtn")
        self.view_toggle_btn.setProperty("iconOnly", "true")
        self.view_toggle_btn.setFixedSize(32, 32)
        self.view_toggle_btn.setIconSize(QSize(18, 18))
        self.view_toggle_btn.setCheckable(True)
        self.view_toggle_btn.setChecked(True)
        self.view_toggle_btn.setToolTip("切換詳情欄")
        self.view_toggle_btn.setAccessibleName("收合或展開右側詳情欄")
        self.view_toggle_btn.clicked.connect(self._on_view_button_clicked)

        content_row.addWidget(self.mode_stack, 1)
        content_row.addWidget(self.view_toggle_btn)
        tb_row.addWidget(tb_content, 1)
        return self.top_toolbar

    def _build_workspace_panes(self) -> QStackedWidget:
        self.left_table_stack = QStackedWidget()
        self._two_line_delegate = TwoLineItemDelegate(self)
        self._progress_delegate = TaskProgressDelegate(self)

        # Index 0: Candidate search results / local match results
        self.candidate_table = self._configure_table(
            ["歌曲", "來源", "版本", "音質"],
            accessible_name="搜尋結果列表",
            multi_select=True,
        )
        self.candidate_table.setItemDelegateForColumn(0, self._two_line_delegate)
        self._cand_col_layout = AutoFitTableColumns(
            self.candidate_table,
            stretch_col=0,
            fit_cols={
                1: ("來源", "JOOX", "網易雲"),
                2: ("版本", "錄音室原版", "Live / 改編"),
                3: ("音質", "24-bit FLAC", "320K MP3", "無串流"),
            },
            min_stretch_w=176,
            extra_pad=28,
        )
        self.candidate_table.itemSelectionChanged.connect(self._on_candidate_selected)
        self.candidate_table.cellDoubleClicked.connect(self._on_candidate_double_clicked)
        self.candidate_table.customContextMenuRequested.connect(self._on_candidate_context_menu)

        self.search_mode_bar = SearchModeCapsuleBar()
        self.search_mode_bar.mode_changed.connect(self._on_gd_search_mode_changed)
        self.search_mode_bar.import_json_requested.connect(self._prompt_import_gd_json)
        self.search_mode_bar.json_file_dropped.connect(self._import_gd_json_file)

        self.cand_filter_bar = FilterPillBar()
        self.cand_filter_bar.setVisible(False)
        self.cand_table_wrap = TableWithEmptyState(self.candidate_table)

        cand_pane = QWidget()
        cand_vbox = QVBoxLayout(cand_pane)
        cand_vbox.setContentsMargins(0, 0, 0, 0)
        cand_vbox.setSpacing(0)
        cand_vbox.addWidget(self.search_mode_bar)
        cand_vbox.addWidget(self.cand_filter_bar)
        cand_vbox.addWidget(self.cand_table_wrap, 1)
        self.left_table_stack.addWidget(cand_pane)

        # Index 1: Batch folder completion
        self.batch_table = self._configure_table(
            ["選取", "音檔 / 匹配結果", "歌詞", "狀態"],
            accessible_name="資料夾批次處理列表",
        )
        self.batch_table.setItemDelegateForColumn(1, self._two_line_delegate)
        self._batch_col_layout = AutoFitTableColumns(
            self.batch_table,
            stretch_col=1,
            fixed_cols={0: 52},
            fit_cols={
                2: ("歌詞", "逐字", "逐行"),
                3: ("狀態", "待處理", "已備妥", "已完成", "已跳過"),
            },
            min_stretch_w=120,
            max_fit_widths={3: 90},
        )
        self.batch_table.cellChanged.connect(self._on_batch_cell_changed)
        self.batch_table.itemSelectionChanged.connect(self._on_batch_row_selected)
        self.batch_table.cellDoubleClicked.connect(self._on_batch_row_double_clicked)
        self.batch_table.customContextMenuRequested.connect(self._on_batch_context_menu)

        self.batch_filter_bar = FilterPillBar()
        self.batch_filter_bar.setVisible(False)
        batch_meta = QWidget()
        batch_meta.setObjectName("TransparentWrap")
        bm_row = QHBoxLayout(batch_meta)
        bm_row.setContentsMargins(0, 0, 0, 0)
        bm_row.setSpacing(8)
        self.batch_folder_label = QLabel("")
        self.batch_folder_label.setObjectName("MutedLabel")
        self.batch_folder_label.setMaximumWidth(160)
        self.batch_count_label = QLabel("0 / 0 首")
        self.batch_count_label.setObjectName("MutedLabel")
        bm_row.addWidget(self.batch_folder_label)
        bm_row.addWidget(self.batch_count_label)
        self.batch_filter_bar.set_right_widget(batch_meta)

        self.batch_table_wrap = TableWithEmptyState(self.batch_table)
        self.batch_table_wrap.set_content(
            "選擇或拖放資料夾",
            "支援 FLAC · MP3 · M4A · WAV · OGG · OPUS",
            "folder",
            cta_text="選擇資料夾",
            on_cta=self._pick_batch_folder,
        )
        self.batch_table_wrap.set_empty(True)

        batch_pane = QWidget()
        batch_vbox = QVBoxLayout(batch_pane)
        batch_vbox.setContentsMargins(0, 0, 0, 0)
        batch_vbox.setSpacing(0)
        batch_vbox.addWidget(self.batch_filter_bar)
        batch_vbox.addWidget(self.batch_table_wrap, 1)
        self.left_table_stack.addWidget(batch_pane)

        # Index 2: Download queue & history
        self.queue_table = self._configure_table(
            ["檔案名稱", "音質 / 大小", "進度", "狀態", "建立時間"],
            accessible_name="下載佇列列表",
        )
        self.queue_table.setItemDelegateForColumn(0, self._two_line_delegate)
        self.queue_table.setItemDelegateForColumn(2, self._progress_delegate)
        self.queue_table.setItemDelegateForColumn(3, self._two_line_delegate)
        self._queue_col_layout = AutoFitTableColumns(
            self.queue_table,
            stretch_col=0,
            fixed_cols={2: 108},
            fit_cols={
                1: ("音質 / 大小", "24-bit FLAC · 96 kHz"),
                3: ("狀態", "8.0 MB/s · 約 9 秒", "38.0 MB / 68.0 MB"),
                4: ("建立時間", "12-04 01:23"),
            },
            min_stretch_w=148,
            max_fit_widths={1: 152, 3: 124, 4: 100},
            extra_pad=18,
            collapsible_cols=((4, 640),),
        )
        self._table_col_layouts = (
            self._cand_col_layout,
            self._batch_col_layout,
            self._queue_col_layout,
        )
        self.queue_table.customContextMenuRequested.connect(self._on_queue_context_menu)
        self.queue_table.cellDoubleClicked.connect(self._on_queue_row_double_clicked)

        self.queue_filter_bar = FilterPillBar()
        self.queue_filter_bar.setVisible(False)
        self.queue_view_summary_label = QLabel("")
        self.queue_view_summary_label.setObjectName("MutedLabel")

        self.queue_table_wrap = TableWithEmptyState(self.queue_table)
        self.queue_table_wrap.set_content(
            "尚無下載任務",
            "從「線上搜尋」加入歌曲至佇列",
            "queue",
            cta_text="新增下載",
            on_cta=self._jump_to_new_search,
        )
        self.queue_table_wrap.set_empty(True)

        self.queue_stage_bar = MultiStageProgressBar()
        self.queue_stage_bar.setVisible(False)

        # Bottom-right queue download execution footer (keeps download controls separated from top list management)
        self.queue_footer = QFrame()
        self.queue_footer.setObjectName("QueueFooter")
        qf_row = QHBoxLayout(self.queue_footer)
        qf_row.setContentsMargins(16, 12, 16, 12)
        qf_row.setSpacing(8)
        self.queue_retry_failed_btn = QPushButton("重試失敗")
        self.queue_retry_failed_btn.setObjectName("IconToolBtn")
        self.queue_retry_failed_btn.clicked.connect(self._retry_failed_queue_items)

        self.queue_pause_btn = QPushButton("暫停下載")
        self.queue_pause_btn.setObjectName("IconToolBtn")
        self.queue_pause_btn.setMinimumWidth(92)
        self.queue_pause_btn.setVisible(False)
        self.queue_pause_btn.setEnabled(False)
        self.queue_pause_btn.setToolTip("暫停下載")
        self.queue_pause_btn.clicked.connect(self._on_queue_pause_or_resume_clicked)

        self.queue_view_start_btn = QPushButton("開始下載")
        self.queue_view_start_btn.setObjectName("PrimaryButton")
        self.queue_view_start_btn.setMinimumWidth(96)
        self.queue_view_start_btn.clicked.connect(self._on_queue_start_or_stop_clicked)

        qf_row.addWidget(self.queue_view_summary_label, 0, Qt.AlignmentFlag.AlignVCenter)
        qf_row.addStretch(1)
        qf_row.addWidget(self.queue_retry_failed_btn)
        qf_row.addWidget(self.queue_pause_btn)
        qf_row.addWidget(self.queue_view_start_btn)

        queue_pane = QWidget()
        queue_vbox = QVBoxLayout(queue_pane)
        queue_vbox.setContentsMargins(0, 0, 0, 0)
        queue_vbox.setSpacing(0)
        queue_vbox.addWidget(self.queue_filter_bar)
        queue_vbox.addWidget(self.queue_stage_bar)
        queue_vbox.addWidget(self.queue_table_wrap, 1)
        queue_vbox.addWidget(self.queue_footer)
        self.left_table_stack.addWidget(queue_pane)

        return self.left_table_stack

    def _build_inspector_pane(self) -> QFrame:
        self.inspector_pane = ClipDrawerFrame()
        self.inspector_pane.setObjectName("InspectorPane")
        self.inspector_pane.setMinimumWidth(440)
        self._inspector_inner = QWidget()
        self._inspector_inner.setObjectName("TransparentWrap")
        insp_outer = QVBoxLayout(self._inspector_inner)
        insp_outer.setContentsMargins(0, 0, 0, 0)
        insp_outer.setSpacing(0)
        self.inspector_pane.set_inner(self._inspector_inner)

        insp_body = QWidget()
        insp_body.setObjectName("TransparentWrap")
        right_layout = QVBoxLayout(insp_body)
        right_layout.setContentsMargins(16, 12, 16, 12)
        right_layout.setSpacing(10)

        meta_top = QHBoxLayout()
        meta_top.setContentsMargins(0, 0, 0, 0)
        meta_top.setSpacing(16)

        cover_col = QVBoxLayout()
        cover_col.setContentsMargins(0, 0, 0, 0)
        cover_col.setSpacing(6)

        cover_nav_row = QHBoxLayout()
        cover_nav_row.setContentsMargins(0, 0, 0, 0)
        cover_nav_row.setSpacing(4)

        self.cover_prev_btn = QPushButton()
        self.cover_prev_btn.setObjectName("CoverNavBtn")
        self.cover_prev_btn.setFixedSize(24, 24)
        self.cover_prev_btn.setIconSize(QSize(13, 13))
        self.cover_prev_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.cover_prev_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cover_prev_btn.setToolTip("上一張封面")
        self.cover_prev_btn.setAccessibleName("切換至上一張封面")
        self.cover_prev_btn.setEnabled(False)
        self.cover_prev_btn.clicked.connect(lambda: self._step_cover_candidate(-1))

        self.cover_label = QLabel("尚無封面")
        self.cover_label.setFixedSize(128, 128)
        self.cover_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_label.setObjectName("CoverPreview")
        self.cover_label.setProperty("hasCover", "false")
        self.cover_label.setToolTip("點擊放大 · 拖放換圖")

        cover_overlay_lay = QVBoxLayout(self.cover_label)
        cover_overlay_lay.setContentsMargins(6, 6, 6, 0)
        cover_overlay_lay.setSpacing(0)
        self.cover_source_badge = QLabel("")
        self.cover_source_badge.setObjectName("CoverSourceBadge")
        self.cover_source_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_source_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.cover_source_badge.setVisible(False)
        cover_overlay_lay.addWidget(self.cover_source_badge, 0, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        cover_overlay_lay.addStretch(1)

        self.cover_next_btn = QPushButton()
        self.cover_next_btn.setObjectName("CoverNavBtn")
        self.cover_next_btn.setFixedSize(24, 24)
        self.cover_next_btn.setIconSize(QSize(13, 13))
        self.cover_next_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.cover_next_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cover_next_btn.setToolTip("下一張封面")
        self.cover_next_btn.setAccessibleName("切換至下一張封面")
        self.cover_next_btn.setEnabled(False)
        self.cover_next_btn.clicked.connect(lambda: self._step_cover_candidate(1))

        cover_nav_row.addWidget(self.cover_prev_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        cover_nav_row.addWidget(self.cover_label, 0, Qt.AlignmentFlag.AlignVCenter)
        cover_nav_row.addWidget(self.cover_next_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.cover_dim_label = QLabel("—")
        self.cover_dim_label.setFixedHeight(18)
        self.cover_dim_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_dim_label.setObjectName("MutedLabel")

        cover_btn_wrap = QWidget()
        cover_btn_wrap.setObjectName("TransparentWrap")
        cover_btn_wrap.setFixedWidth(128)
        cover_btn_row = QHBoxLayout(cover_btn_wrap)
        cover_btn_row.setContentsMargins(0, 0, 0, 0)
        cover_btn_row.setSpacing(4)
        self.replace_cover_btn = QPushButton("更換")
        self.replace_cover_btn.setObjectName("IconToolBtn")
        self.replace_cover_btn.setProperty("compact", "true")
        self.replace_cover_btn.setFixedHeight(26)
        self.replace_cover_btn.setIconSize(QSize(13, 13))
        self.replace_cover_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.replace_cover_btn.setToolTip("更換封面")
        self.replace_cover_btn.setAccessibleName("更換封面圖片")
        self.replace_cover_btn.setEnabled(False)
        self.replace_cover_btn.clicked.connect(self._pick_local_cover)

        self.save_cover_btn = QPushButton("下載")
        self.save_cover_btn.setObjectName("IconToolBtn")
        self.save_cover_btn.setProperty("compact", "true")
        self.save_cover_btn.setFixedHeight(26)
        self.save_cover_btn.setIconSize(QSize(13, 13))
        self.save_cover_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_cover_btn.setToolTip("另存封面")
        self.save_cover_btn.setAccessibleName("下載封面圖片")
        self.save_cover_btn.setEnabled(False)
        self.save_cover_btn.clicked.connect(self._save_cover_to_file)

        cover_btn_row.addWidget(self.replace_cover_btn, 1)
        cover_btn_row.addWidget(self.save_cover_btn, 1)

        cover_col.addLayout(cover_nav_row)
        cover_col.addWidget(self.cover_dim_label)
        cover_col.addWidget(cover_btn_wrap, 0, Qt.AlignmentFlag.AlignHCenter)
        cover_col.addStretch(1)

        fields_col = QVBoxLayout()
        fields_col.setContentsMargins(0, 0, 0, 0)
        fields_col.setSpacing(8)
        self.quality_badge = QualityBadgeButton("未選取歌曲")
        self.quality_badge.setAccessibleName("音質資訊與音源切換")
        self.quality_badge.option_selected.connect(self._on_audio_source_changed)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(8)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.title_edit = QLineEdit()
        self.title_edit.setAccessibleName("歌名")
        self.artist_edit = QLineEdit()
        self.artist_edit.setAccessibleName("歌手")
        self.album_edit = QLineEdit()
        self.album_edit.setAccessibleName("專輯")
        for ed in (self.title_edit, self.artist_edit, self.album_edit):
            ed.textEdited.connect(self._on_editor_field_changed)
        form.addRow("歌名", self.title_edit)
        form.addRow("歌手", self.artist_edit)
        form.addRow("專輯", self.album_edit)

        self.more_tags_btn = QPushButton("進階標籤")
        self.more_tags_btn.setObjectName("MoreTagsToggle")
        self.more_tags_btn.setCheckable(True)
        self.more_tags_btn.setIconSize(QSize(12, 12))
        self.more_tags_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_tags_btn.setAccessibleName("展開或收合進階標籤欄位")
        self.more_tags_btn.clicked.connect(self._toggle_more_tags)

        self.more_tags_widget = QWidget()
        self.more_tags_widget.setObjectName("TransparentWrap")
        self.more_tags_widget.setVisible(False)
        adv_form = QFormLayout(self.more_tags_widget)
        adv_form.setContentsMargins(0, 0, 0, 0)
        adv_form.setHorizontalSpacing(8)
        adv_form.setVerticalSpacing(8)
        adv_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.track_num_edit = QLineEdit()
        self.track_num_edit.setPlaceholderText("選填")
        self.track_num_edit.setAccessibleName("曲目編號")
        self.year_edit = QLineEdit()
        self.year_edit.setPlaceholderText("選填")
        self.year_edit.setAccessibleName("發行年份")
        self.album_artist_edit = QLineEdit()
        self.album_artist_edit.setPlaceholderText("選填")
        self.album_artist_edit.setAccessibleName("專輯歌手")
        for ed in (self.track_num_edit, self.year_edit, self.album_artist_edit):
            ed.textEdited.connect(self._on_editor_field_changed)
        adv_form.addRow("曲號", self.track_num_edit)
        adv_form.addRow("年份", self.year_edit)
        adv_form.addRow("專輯歌手", self.album_artist_edit)

        self.tag_diff_label = QLabel("")
        self.tag_diff_label.setObjectName("TagDiffBanner")
        self.tag_diff_label.setWordWrap(True)
        self.tag_diff_label.setVisible(False)

        fields_col.addWidget(self.quality_badge)
        fields_col.addLayout(form)
        fields_col.addWidget(self.more_tags_btn)
        fields_col.addWidget(self.more_tags_widget)
        fields_col.addWidget(self.tag_diff_label)
        fields_col.addStretch(1)

        meta_top.addLayout(cover_col)
        meta_top.addLayout(fields_col, 1)
        right_layout.addLayout(meta_top)

        self.preview_bar = QFrame()
        self.preview_bar.setObjectName("PreviewBar")
        preview_vbox = QVBoxLayout(self.preview_bar)
        preview_vbox.setContentsMargins(10, 6, 10, 6)
        preview_vbox.setSpacing(4)

        time_font = QFont("Consolas")
        time_font.setFamilies(["Cascadia Mono", "Consolas", "Courier New"])
        time_font.setStyleHint(QFont.StyleHint.Monospace)
        time_font.setPixelSize(12)

        seek_row = QHBoxLayout()
        seek_row.setContentsMargins(0, 0, 0, 0)
        seek_row.setSpacing(8)

        self.preview_elapsed_label = QLabel("00:00.00")
        self.preview_elapsed_label.setObjectName("PreviewTimeLabel")
        self.preview_elapsed_label.setFont(time_font)
        self.preview_elapsed_label.setFixedWidth(58)
        self.preview_elapsed_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.preview_slider = RoundedSlider(Qt.Orientation.Horizontal, ignore_wheel=True)
        self.preview_slider.setAccessibleName("試聽進度")
        self.preview_slider.setMinimumWidth(64)
        self.preview_slider.setRange(0, 1000)
        self.preview_slider.setEnabled(False)
        self.preview_slider.sliderPressed.connect(self._on_preview_slider_pressed)
        self.preview_slider.sliderMoved.connect(self._on_preview_slider_moved)
        self.preview_slider.sliderReleased.connect(self._on_preview_slider_released)

        self.preview_total_label = QLabel("00:00.00")
        self.preview_total_label.setObjectName("PreviewTimeLabel")
        self.preview_total_label.setFont(time_font)
        self.preview_total_label.setFixedWidth(58)
        self.preview_total_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        seek_row.addWidget(self.preview_elapsed_label)
        seek_row.addWidget(self.preview_slider, 1)
        seek_row.addWidget(self.preview_total_label)
        preview_vbox.addLayout(seek_row)

        ctrl_row = QHBoxLayout()
        ctrl_row.setContentsMargins(0, 0, 0, 0)
        ctrl_row.setSpacing(4)

        def _make_transport_btn(
            *,
            tooltip: str,
            accessible_name: str,
            icon_px: int = 15,
            checkable: bool = False,
            enabled: bool = True,
        ) -> QPushButton:
            btn = QPushButton()
            btn.setObjectName("IconToolBtn")
            btn.setProperty("iconOnly", "true")
            btn.setProperty("compact", "true")
            btn.setFixedSize(26, 26)
            btn.setIconSize(QSize(icon_px, icon_px))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(tooltip)
            btn.setAccessibleName(accessible_name)
            btn.setCheckable(checkable)
            btn.setEnabled(enabled)
            return btn

        self.preview_shuffle_btn = _make_transport_btn(
            tooltip="隨機播放：關閉",
            accessible_name="切換隨機播放",
            checkable=True,
        )
        self.preview_shuffle_btn.clicked.connect(self._toggle_preview_shuffle)

        self.preview_prev_btn = _make_transport_btn(
            tooltip="上一首",
            accessible_name="上一首",
            enabled=False,
        )
        self.preview_prev_btn.clicked.connect(lambda: self._step_preview_track(-1))

        self.preview_back10_btn = _make_transport_btn(
            tooltip="倒轉 10 秒",
            accessible_name="倒轉 10 秒",
            icon_px=16,
            enabled=False,
        )
        self.preview_back10_btn.clicked.connect(lambda: self._seek_preview_relative(-10.0))

        self.preview_play_btn = QPushButton()
        self.preview_play_btn.setObjectName("PreviewPlayBtn")
        self.preview_play_btn.setFixedSize(32, 32)
        self.preview_play_btn.setIconSize(QSize(16, 16))
        self.preview_play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preview_play_btn.setToolTip("播放")
        self.preview_play_btn.setAccessibleName("播放或暫停")
        self.preview_play_btn.setEnabled(False)
        self.preview_play_btn.clicked.connect(self._toggle_preview_play)

        self.preview_fwd10_btn = _make_transport_btn(
            tooltip="快轉 10 秒",
            accessible_name="快轉 10 秒",
            icon_px=16,
            enabled=False,
        )
        self.preview_fwd10_btn.clicked.connect(lambda: self._seek_preview_relative(10.0))

        self.preview_next_btn = _make_transport_btn(
            tooltip="下一首",
            accessible_name="下一首",
            enabled=False,
        )
        self.preview_next_btn.clicked.connect(lambda: self._step_preview_track(1))

        self.preview_repeat_btn = _make_transport_btn(
            tooltip="循環模式：關閉",
            accessible_name="切換循環模式",
            checkable=True,
        )
        self.preview_repeat_btn.clicked.connect(self._cycle_preview_repeat)

        self.preview_mute_btn = _make_transport_btn(
            tooltip="切換靜音",
            accessible_name="靜音或取消靜音",
            icon_px=15,
        )
        self.preview_mute_btn.clicked.connect(self._toggle_preview_mute)

        self.preview_volume_slider = RoundedSlider(Qt.Orientation.Horizontal, ignore_wheel=False)
        self.preview_volume_slider.setAccessibleName("試聽音量")
        self.preview_volume_slider.setRange(0, 100)
        self.preview_volume_slider.setValue(80)
        self.preview_volume_slider.setFixedWidth(60)
        self.preview_volume_slider.valueChanged.connect(self._on_volume_slider_changed)

        self.copy_url_btn = _make_transport_btn(
            tooltip="複製連結",
            accessible_name="複製試聽連結",
            icon_px=14,
            enabled=False,
        )
        self.copy_url_btn.setVisible(False)
        self.copy_url_btn.clicked.connect(self._copy_preview_url)

        ctrl_row.addWidget(self.preview_shuffle_btn)
        ctrl_row.addWidget(self.preview_prev_btn)
        ctrl_row.addWidget(self.preview_back10_btn)
        ctrl_row.addWidget(self.preview_play_btn)
        ctrl_row.addWidget(self.preview_fwd10_btn)
        ctrl_row.addWidget(self.preview_next_btn)
        ctrl_row.addWidget(self.preview_repeat_btn)
        ctrl_row.addStretch(1)
        ctrl_row.addWidget(self.preview_mute_btn)
        ctrl_row.addWidget(self.preview_volume_slider)
        ctrl_row.addWidget(self.copy_url_btn)
        preview_vbox.addLayout(ctrl_row)
        right_layout.addWidget(self.preview_bar)

        self.inspector_section_divider = QFrame()
        self.inspector_section_divider.setObjectName("InspectorDivider")
        self.inspector_section_divider.setFixedHeight(1)
        right_layout.addSpacing(2)
        right_layout.addWidget(self.inspector_section_divider)
        right_layout.addSpacing(2)

        lyric_controls = QVBoxLayout()
        lyric_controls.setContentsMargins(0, 0, 0, 0)
        lyric_controls.setSpacing(8)

        lyric_row1 = QHBoxLayout()
        lyric_row1.setContentsMargins(0, 0, 0, 0)
        lyric_row1.setSpacing(6)
        lyric_title = QLabel("歌詞")
        lyric_title.setObjectName("InspectorSectionTitle")

        self.lyric_type_badge = QLabel("尚無歌詞")
        self.lyric_type_badge.setObjectName("LyricBadge")
        self.lyric_type_badge.setProperty("lyricState", "neutral")

        self.lyric_style_combo = SafeComboBox()
        self.lyric_style_combo.setObjectName("CompactCombo")
        self.lyric_style_combo.setToolTip("歌詞格式")
        self.lyric_style_combo.setAccessibleName("切換歌詞輸出格式")
        self.lyric_style_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.lyric_style_combo.view().setTextElideMode(Qt.TextElideMode.ElideNone)
        for style in LyricsStyle:
            self.lyric_style_combo.addItem(style.short_label, style)
        self.lyric_style_combo.currentIndexChanged.connect(self._on_lyric_style_changed)

        self.refetch_lyrics_btn = QPushButton()
        self.refetch_lyrics_btn.setObjectName("IconToolBtn")
        self.refetch_lyrics_btn.setProperty("iconOnly", "true")
        self.refetch_lyrics_btn.setProperty("compact", "28")
        self.refetch_lyrics_btn.setFixedSize(28, 28)
        self.refetch_lyrics_btn.setIconSize(QSize(14, 14))
        self.refetch_lyrics_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refetch_lyrics_btn.setToolTip("重抓歌詞")
        self.refetch_lyrics_btn.setAccessibleName("重抓歌詞")
        self.refetch_lyrics_btn.clicked.connect(self._refetch_lyrics)

        self.save_lyrics_btn = QPushButton()
        self.save_lyrics_btn.setObjectName("IconToolBtn")
        self.save_lyrics_btn.setProperty("iconOnly", "true")
        self.save_lyrics_btn.setProperty("compact", "28")
        self.save_lyrics_btn.setFixedSize(28, 28)
        self.save_lyrics_btn.setIconSize(QSize(14, 14))
        self.save_lyrics_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_lyrics_btn.setToolTip("另存歌詞")
        self.save_lyrics_btn.setAccessibleName("另存歌詞")
        self.save_lyrics_btn.setEnabled(False)
        self.save_lyrics_btn.clicked.connect(self._save_lyrics_to_file)

        self.clear_lyrics_btn = QPushButton()
        self.clear_lyrics_btn.setObjectName("IconToolBtn")
        self.clear_lyrics_btn.setProperty("iconOnly", "true")
        self.clear_lyrics_btn.setProperty("compact", "28")
        self.clear_lyrics_btn.setFixedSize(28, 28)
        self.clear_lyrics_btn.setIconSize(QSize(14, 14))
        self.clear_lyrics_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_lyrics_btn.setToolTip("清除歌詞")
        self.clear_lyrics_btn.setAccessibleName("清除歌詞")
        self.clear_lyrics_btn.setEnabled(False)
        self.clear_lyrics_btn.clicked.connect(self._clear_lyrics)

        # Match total width of [refetch, save, clear] to lyric_offset_spin (104px) so
        # lyric_style_combo's right edge aligns flush with lyric_combo directly below it.
        lyric_actions_wrap = QWidget()
        lyric_actions_wrap.setObjectName("TransparentWrap")
        lyric_actions_wrap.setFixedWidth(104)
        lyric_actions_row = QHBoxLayout(lyric_actions_wrap)
        lyric_actions_row.setContentsMargins(0, 0, 0, 0)
        lyric_actions_row.setSpacing(10)
        lyric_actions_row.addWidget(self.refetch_lyrics_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        lyric_actions_row.addWidget(self.save_lyrics_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        lyric_actions_row.addWidget(self.clear_lyrics_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        lyric_row1.addWidget(lyric_title, 0, Qt.AlignmentFlag.AlignVCenter)
        lyric_row1.addWidget(self.lyric_type_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        lyric_row1.addStretch(1)
        lyric_row1.addWidget(self.lyric_style_combo, 0, Qt.AlignmentFlag.AlignVCenter)
        lyric_row1.addWidget(lyric_actions_wrap, 0, Qt.AlignmentFlag.AlignVCenter)
        lyric_controls.addLayout(lyric_row1)

        lyric_row2 = QHBoxLayout()
        lyric_row2.setContentsMargins(0, 0, 0, 0)
        lyric_row2.setSpacing(6)
        self.lyric_combo = SafeComboBox()
        self.lyric_combo.setObjectName("CompactCombo")
        self.lyric_combo.setAccessibleName("切換歌詞候選來源")
        self.lyric_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.lyric_combo.setMinimumContentsLength(16)
        self.lyric_combo.view().setTextElideMode(Qt.TextElideMode.ElideNone)
        self.lyric_combo.currentIndexChanged.connect(self._on_lyric_candidate_changed)

        self.lyric_offset_spin = LyricOffsetSpinBox()
        self.lyric_offset_spin.setFixedWidth(104)
        self.lyric_offset_spin.valueChanged.connect(self._on_lyric_offset_changed)

        lyric_row2.addWidget(self.lyric_combo, 1)
        lyric_row2.addWidget(self.lyric_offset_spin, 0)
        lyric_controls.addLayout(lyric_row2)
        right_layout.addLayout(lyric_controls)

        self.lyrics_view = DualModeLyricsView()
        self.lyrics_view.seek_requested.connect(self._on_lyrics_preview_seek)
        self.lyrics_edit = self.lyrics_view.raw_editor
        self.lyrics_edit.setAccessibleName("逐字歌詞編輯區")
        mono = QFont("Consolas")
        mono.setFamilies(["Cascadia Mono", "Consolas", "Courier New"])
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPixelSize(12)
        self.lyrics_edit.setFont(mono)
        self.lyrics_edit.setPlaceholderText("尚無歌詞")
        self.lyrics_edit.textChanged.connect(self._on_lyrics_text_changed)
        right_layout.addWidget(self.lyrics_view, 1)
        insp_outer.addWidget(insp_body, 1)

        self.inspector_footer = QFrame()
        self.inspector_footer.setObjectName("InspectorFooter")
        foot_row = QHBoxLayout(self.inspector_footer)
        foot_row.setContentsMargins(16, 12, 16, 12)
        foot_row.setSpacing(8)

        self.gd_queue_bar = QFrame()
        self.gd_queue_bar.setObjectName("QueueBar")
        q_row = QHBoxLayout(self.gd_queue_bar)
        q_row.setContentsMargins(0, 0, 0, 0)
        q_row.setSpacing(8)
        self.queue_add_btn = QPushButton("加入佇列")
        self.queue_add_btn.setObjectName("IconToolBtn")
        self.queue_add_btn.setEnabled(False)
        self.queue_add_btn.clicked.connect(lambda: self._add_selected_to_gd_queue())
        self.queue_status_label = QLabel("佇列：0 首")
        self.queue_status_label.setObjectName("MutedLabel")
        self.queue_start_btn = QPushButton("開始佇列")
        self.queue_start_btn.setObjectName("IconToolBtn")
        self.queue_start_btn.setEnabled(False)
        self.queue_start_btn.clicked.connect(self._trigger_gd_queue_download)
        q_row.addWidget(self.queue_add_btn)
        q_row.addWidget(self.queue_status_label)
        q_row.addWidget(self.queue_start_btn)

        self.footer_progress_wrap = QWidget()
        self.footer_progress_wrap.setObjectName("TransparentWrap")
        fp_row = QHBoxLayout(self.footer_progress_wrap)
        fp_row.setContentsMargins(0, 0, 0, 0)
        fp_row.setSpacing(6)

        self.progress_bar = RoundedProgressBar()
        self.progress_bar.setObjectName("SlimProgress")
        self.progress_bar.setFixedSize(96, 8)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)

        self.progress_pct_label = QLabel("")
        self.progress_pct_label.setObjectName("FooterProgressPct")
        self.progress_pct_label.setMinimumWidth(32)
        self.progress_pct_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.progress_pct_label.setVisible(False)

        self.footer_pause_btn = QPushButton()
        self.footer_pause_btn.setObjectName("IconToolBtn")
        self.footer_pause_btn.setProperty("iconOnly", "true")
        self.footer_pause_btn.setProperty("compact", "true")
        self.footer_pause_btn.setFixedSize(26, 26)
        self.footer_pause_btn.setIconSize(QSize(13, 13))
        self.footer_pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.footer_pause_btn.setToolTip("暫停下載")
        self.footer_pause_btn.setAccessibleName("暫停或繼續下載")
        self.footer_pause_btn.setVisible(False)
        self.footer_pause_btn.setEnabled(False)
        self.footer_pause_btn.clicked.connect(self._toggle_active_download_pause)

        self.footer_cancel_btn = QPushButton()
        self.footer_cancel_btn.setObjectName("IconToolBtn")
        self.footer_cancel_btn.setProperty("iconOnly", "true")
        self.footer_cancel_btn.setProperty("compact", "true")
        self.footer_cancel_btn.setFixedSize(26, 26)
        self.footer_cancel_btn.setIconSize(QSize(13, 13))
        self.footer_cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.footer_cancel_btn.setToolTip("取消作業")
        self.footer_cancel_btn.setAccessibleName("取消進行中任務")
        self.footer_cancel_btn.setVisible(False)
        self.footer_cancel_btn.setEnabled(False)
        self.footer_cancel_btn.clicked.connect(self._cancel_active_task)

        fp_row.addWidget(self.progress_bar, 0, Qt.AlignmentFlag.AlignVCenter)
        fp_row.addWidget(self.progress_pct_label, 0, Qt.AlignmentFlag.AlignVCenter)
        fp_row.addWidget(self.footer_pause_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        fp_row.addWidget(self.footer_cancel_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.footer_progress_wrap.setVisible(False)

        self.export_btn = QPushButton("下載輸出")
        self.export_btn.setObjectName("PrimaryButton")
        self.export_btn.setMinimumWidth(96)
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._trigger_export)

        foot_row.addWidget(self.gd_queue_bar)
        foot_row.addStretch(1)
        foot_row.addWidget(self.footer_progress_wrap)
        foot_row.addWidget(self.export_btn)
        insp_outer.addWidget(self.inspector_footer)
        return self.inspector_pane

    def _build_status_bar(self) -> QFrame:
        self.status_bar = QFrame()
        self.status_bar.setObjectName("StatusBar")
        self.status_bar.setFixedHeight(32)
        sb_row = QHBoxLayout(self.status_bar)
        sb_row.setContentsMargins(12, 0, 12, 0)
        sb_row.setSpacing(8)

        self.speed_label = QLabel("↓ 0 B/s")
        self.speed_label.setObjectName("SpeedLabel")
        self.speed_label.setProperty("idle", "true")

        self.status_label = QLabel("已就緒")
        self.status_label.setObjectName("MutedLabel")
        self.status_label.setMinimumWidth(0)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        # Compact global "Now Playing" controls: looping marquee title + mini Play/Pause & Repeat on the right
        self.now_playing_wrap = QWidget()
        self.now_playing_wrap.setObjectName("TransparentWrap")
        np_row = QHBoxLayout(self.now_playing_wrap)
        np_row.setContentsMargins(0, 0, 0, 0)
        np_row.setSpacing(6)

        self.now_playing_label_btn = MarqueeTitleButton(width=168, height=22, parent=self.now_playing_wrap)
        self.now_playing_label_btn.setToolTip("定位目前曲目")
        self.now_playing_label_btn.setAccessibleName("定位至正在播放的曲目")
        self.now_playing_label_btn.clicked.connect(self._focus_now_playing_track)

        self.now_playing_toggle_btn = QPushButton()
        self.now_playing_toggle_btn.setObjectName("MiniPreviewPlayBtn")
        self.now_playing_toggle_btn.setFixedSize(24, 24)
        self.now_playing_toggle_btn.setIconSize(QSize(12, 12))
        self.now_playing_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.now_playing_toggle_btn.setToolTip("播放")
        self.now_playing_toggle_btn.setAccessibleName("狀態列播放或暫停")
        self.now_playing_toggle_btn.clicked.connect(self._toggle_global_now_playing)

        self.now_playing_repeat_btn = QPushButton()
        self.now_playing_repeat_btn.setObjectName("IconToolBtn")
        self.now_playing_repeat_btn.setProperty("iconOnly", "true")
        self.now_playing_repeat_btn.setProperty("compact", "true")
        self.now_playing_repeat_btn.setCheckable(True)
        self.now_playing_repeat_btn.setFixedSize(22, 22)
        self.now_playing_repeat_btn.setIconSize(QSize(13, 13))
        self.now_playing_repeat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.now_playing_repeat_btn.setToolTip("循環模式：關閉")
        self.now_playing_repeat_btn.setAccessibleName("狀態列切換循環模式")
        self.now_playing_repeat_btn.clicked.connect(self._cycle_preview_repeat)

        np_row.addWidget(self.now_playing_label_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        np_row.addWidget(self.now_playing_toggle_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        np_row.addWidget(self.now_playing_repeat_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.now_playing_wrap.setVisible(False)

        # Fallback progress cluster shown in the status bar only when the inspector footer is hidden (e.g. Queue view)
        self.status_progress_wrap = QWidget()
        self.status_progress_wrap.setObjectName("TransparentWrap")
        sp_row = QHBoxLayout(self.status_progress_wrap)
        sp_row.setContentsMargins(0, 0, 0, 0)
        sp_row.setSpacing(6)
        self.status_progress_bar = RoundedProgressBar()
        self.status_progress_bar.setObjectName("SlimProgress")
        self.status_progress_bar.setFixedSize(96, 8)
        self.status_progress_bar.setRange(0, 100)
        self.status_progress_bar.setValue(0)
        self.status_progress_pct_label = QLabel("")
        self.status_progress_pct_label.setObjectName("FooterProgressPct")
        self.status_progress_pct_label.setMinimumWidth(32)
        self.status_progress_pct_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        sp_row.addWidget(self.status_progress_bar, 0, Qt.AlignmentFlag.AlignVCenter)
        sp_row.addWidget(self.status_progress_pct_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.status_progress_wrap.setVisible(False)

        self.status_pause_btn = QPushButton()
        self.status_pause_btn.setObjectName("IconToolBtn")
        self.status_pause_btn.setProperty("iconOnly", "true")
        self.status_pause_btn.setProperty("compact", "22")
        self.status_pause_btn.setFixedSize(22, 22)
        self.status_pause_btn.setIconSize(QSize(13, 13))
        self.status_pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.status_pause_btn.setToolTip("暫停下載")
        self.status_pause_btn.setAccessibleName("暫停或繼續下載")
        self.status_pause_btn.setVisible(False)
        self.status_pause_btn.setEnabled(False)
        self.status_pause_btn.clicked.connect(self._toggle_active_download_pause)

        self.cancel_btn = QPushButton()
        self.cancel_btn.setObjectName("IconToolBtn")
        self.cancel_btn.setProperty("iconOnly", "true")
        self.cancel_btn.setProperty("compact", "22")
        self.cancel_btn.setFixedSize(22, 22)
        self.cancel_btn.setIconSize(QSize(13, 13))
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.setToolTip("取消作業")
        self.cancel_btn.setAccessibleName("取消進行中任務")
        self.cancel_btn.setVisible(False)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_active_task)

        self.api_quota_capsule = ApiQuotaCapsule()

        self.open_output_btn = QPushButton("")
        self.open_output_btn.setObjectName("StatusPillBtn")
        self.open_output_btn.setMaximumWidth(280)
        self.open_output_btn.setAccessibleName("開啟輸出資料夾")
        self.open_output_btn.clicked.connect(self._open_output_dir)

        self.status_24bit_pill = QPushButton("24-bit")
        self.status_24bit_pill.setObjectName("StatusPillBtn")
        self.status_24bit_pill.setToolTip("鎖定 24-bit 無損")
        self.status_24bit_pill.clicked.connect(self._toggle_24bit_guard)

        self.status_preset_pill = QPushButton()
        self.status_preset_pill.setObjectName("StatusPillBtn")
        self.status_preset_pill.setFixedWidth(74)
        self.status_preset_pill.setToolTip("切換主題色彩")
        self.status_preset_pill.clicked.connect(self._show_preset_preview_menu)

        self.status_update_pill = QPushButton("")
        self.status_update_pill.setObjectName("StatusUpdateBtn")
        self.status_update_pill.setVisible(False)
        self.status_update_pill.setToolTip("查看可用更新")
        self.status_update_pill.clicked.connect(self._open_latest_update_dialog)

        self.version_label = QLabel(f"v{APP_VERSION}")
        self.version_label.setObjectName("MutedLabel")

        self._status_separators: list[QFrame] = []

        def _add_sep(*, visible: bool = True) -> QFrame:
            sep = self._make_status_sep(self.status_bar)
            self._status_separators.append(sep)
            sb_row.addWidget(sep, 0, Qt.AlignmentFlag.AlignVCenter)
            if not visible:
                sep.setVisible(False)
            return sep

        sb_row.addWidget(self.speed_label)
        _add_sep()
        sb_row.addWidget(self.status_label, 1)
        self._status_now_playing_sep = _add_sep(visible=False)
        sb_row.addWidget(self.now_playing_wrap)
        self._status_prog_sep = _add_sep(visible=False)
        sb_row.addWidget(self.status_progress_wrap)
        self._status_cancel_sep = _add_sep(visible=False)
        sb_row.addWidget(self.status_pause_btn)
        sb_row.addWidget(self.cancel_btn)
        _add_sep()
        sb_row.addWidget(self.api_quota_capsule)
        _add_sep()
        sb_row.addWidget(self.open_output_btn)
        _add_sep()
        sb_row.addWidget(self.status_24bit_pill)
        _add_sep()
        sb_row.addWidget(self.status_preset_pill)
        self._status_update_sep = _add_sep(visible=False)
        sb_row.addWidget(self.status_update_pill)
        _add_sep()
        sb_row.addWidget(self.version_label)
        return self.status_bar

    @staticmethod
    def _make_toolbar_page() -> QWidget:
        page = QWidget()
        page.setObjectName("ToolbarPage")
        row = QHBoxLayout(page)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        return page

    @staticmethod
    def _make_toolbar_sep() -> QFrame:
        sep = QFrame()
        sep.setObjectName("ToolbarSep")
        return sep

    @staticmethod
    def _make_status_sep(parent: QWidget | None = None) -> QFrame:
        sep = QFrame(parent)
        sep.setObjectName("StatusSep")
        sep.setFixedSize(1, 14)
        return sep

    @staticmethod
    def _configure_table(headers: list[str], *, accessible_name: str, multi_select: bool = False) -> QTableWidget:
        tbl = QTableWidget(0, len(headers))
        tbl.setAccessibleName(accessible_name)
        tbl.setHorizontalHeaderLabels(headers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
            if multi_select
            else QAbstractItemView.SelectionMode.SingleSelection
        )
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.setAlternatingRowColors(False)
        tbl.setShowGrid(False)
        tbl.setWordWrap(False)
        tbl.setTextElideMode(Qt.TextElideMode.ElideRight)
        tbl.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        tbl.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tbl.verticalHeader().setVisible(False)
        tbl.verticalHeader().setDefaultSectionSize(50)
        return tbl
