#include "ModernDashboardUI.h"

#include <algorithm>
#include <cmath>
#include <iomanip>
#include <sstream>
#include <tuple>

using namespace std;

namespace {

constexpr COLORREF kCanvas = RGB(8, 15, 23);
constexpr COLORREF kSidebar = RGB(9, 20, 30);
constexpr COLORREF kTopbar = RGB(10, 22, 32);
constexpr COLORREF kSurface = RGB(13, 27, 39);
constexpr COLORREF kSurfaceRaised = RGB(17, 34, 47);
constexpr COLORREF kSurfaceSoft = RGB(12, 25, 36);
constexpr COLORREF kBorder = RGB(38, 59, 73);
constexpr COLORREF kBorderStrong = RGB(53, 78, 94);
constexpr COLORREF kText = RGB(229, 237, 242);
constexpr COLORREF kMuted = RGB(143, 162, 174);
constexpr COLORREF kFaint = RGB(93, 116, 130);
constexpr COLORREF kCyan = RGB(22, 188, 220);
constexpr COLORREF kTeal = RGB(43, 205, 167);
constexpr COLORREF kAmber = RGB(239, 179, 62);
constexpr COLORREF kRed = RGB(237, 91, 91);
constexpr COLORREF kBlue = RGB(77, 158, 226);
constexpr COLORREF kGreenSoft = RGB(18, 63, 58);
constexpr COLORREF kAmberSoft = RGB(61, 47, 22);
constexpr COLORREF kRedSoft = RGB(61, 31, 36);

struct Layout {
    int sidebarWidth = 182;
    int topbarHeight = 68;
    int footerHeight = 70;
    int gap = 10;
    int pad = 12;
    RECT content{};
};

double Clamp(double value, double low = 0.0, double high = 100.0) {
    return max(low, min(high, value));
}

string Upper(string value) {
    transform(value.begin(), value.end(), value.begin(), [](unsigned char ch) {
        return static_cast<char>(toupper(ch));
    });
    return value;
}

string DisplayToken(string value) {
    replace(value.begin(), value.end(), '_', ' ');
    return value;
}

string Number(double value, int precision = 0) {
    ostringstream out;
    out << fixed << setprecision(precision) << value;
    return out.str();
}

string Memory(double megabytes) {
    if (megabytes >= 1024.0) return Number(megabytes / 1024.0, 1) + " GB";
    return Number(max(0.0, megabytes), 0) + " MB";
}

string Rate(double kbps) {
    if (kbps >= 1024.0) return Number(kbps / 1024.0, 1) + " MB/s";
    return Number(kbps, 1) + " KB/s";
}

string Percent(double value) {
    return Number(Clamp(value), 0) + "%";
}

void Fill(HDC hdc, const RECT& bounds, COLORREF color) {
    HBRUSH brush = CreateSolidBrush(color);
    FillRect(hdc, &bounds, brush);
    DeleteObject(brush);
}

void Rule(HDC hdc, int x1, int y1, int x2, int y2, COLORREF color);

void Panel(HDC hdc, const RECT& bounds, COLORREF fill, COLORREF border = kBorder, int radius = 8) {
    HBRUSH brush = CreateSolidBrush(fill);
    HPEN pen = CreatePen(PS_SOLID, 1, border);
    const HGDIOBJ oldBrush = SelectObject(hdc, brush);
    const HGDIOBJ oldPen = SelectObject(hdc, pen);
    RoundRect(hdc, bounds.left, bounds.top, bounds.right, bounds.bottom, radius, radius);
    SelectObject(hdc, oldPen);
    SelectObject(hdc, oldBrush);
    DeleteObject(pen);
    DeleteObject(brush);
    // Subtle top highlight gives large panels a sense of depth without alpha.
    if (bounds.right - bounds.left > 160 && bounds.bottom - bounds.top > 40) {
        Rule(hdc, bounds.left + radius, bounds.top + 1, bounds.right - radius, bounds.top + 1, RGB(52, 74, 90));
    }
}

void Rule(HDC hdc, int x1, int y1, int x2, int y2, COLORREF color = kBorder) {
    HPEN pen = CreatePen(PS_SOLID, 1, color);
    const HGDIOBJ old = SelectObject(hdc, pen);
    MoveToEx(hdc, x1, y1, nullptr);
    LineTo(hdc, x2, y2);
    SelectObject(hdc, old);
    DeleteObject(pen);
}

void Text(
    HDC hdc,
    RECT bounds,
    const string& value,
    COLORREF color,
    HFONT font,
    UINT format = DT_LEFT | DT_SINGLELINE | DT_VCENTER | DT_END_ELLIPSIS
) {
    const HGDIOBJ old = SelectObject(hdc, font ? font : GetStockObject(DEFAULT_GUI_FONT));
    SetBkMode(hdc, TRANSPARENT);
    SetTextColor(hdc, color);
    DrawTextA(hdc, value.c_str(), static_cast<int>(value.size()), &bounds, format | DT_NOPREFIX);
    SelectObject(hdc, old);
}

// Guarantees nothing drawn inside the scope escapes the panel, even when a
// text rect is computed from panel-relative offsets on a short window.
struct ClipGuard {
    HDC hdc;
    int saved;
    ClipGuard(HDC device, const RECT& bounds) : hdc(device), saved(SaveDC(device)) {
        IntersectClipRect(hdc, bounds.left, bounds.top, bounds.right, bounds.bottom);
    }
    ~ClipGuard() { RestoreDC(hdc, saved); }
    ClipGuard(const ClipGuard&) = delete;
    ClipGuard& operator=(const ClipGuard&) = delete;
};

RECT Inset(const RECT& bounds, int dx, int dy) {
    return RECT{bounds.left + dx, bounds.top + dy, bounds.right - dx, bounds.bottom - dy};
}

bool RectVisible(const RECT& bounds) {
    return bounds.bottom > bounds.top && bounds.right > bounds.left;
}

// Shared Overview geometry so hit-testing stays in sync with painting.
int OverviewSummaryHeight(int height) {
    return height < 640 ? 54 : 60;
}

int OverviewMetricHeight(int height) {
    return height < 640 ? 100 : 112;
}

int OverviewBodyTop(const RECT& area, int gap) {
    const int height = static_cast<int>(area.bottom - area.top);
    return area.top + OverviewSummaryHeight(height) + gap + OverviewMetricHeight(height) + gap;
}

int OpportunityFooterHeight() {
    return 58;
}

void Label(HDC hdc, int x, int y, int width, const string& value, const DashboardUiFonts& fonts, COLORREF color = kMuted) {
    Text(hdc, RECT{x, y, x + width, y + 20}, value, color, fonts.body);
}

void Value(HDC hdc, int x, int y, int width, const string& value, const DashboardUiFonts& fonts, COLORREF color = kText) {
    Text(hdc, RECT{x, y, x + width, y + 46}, value, color, fonts.value);
}

COLORREF RiskAccent(const string& level) {
    const string normalized = Upper(level);
    if (normalized == "CRITICAL") return kRed;
    if (normalized == "WARNING") return kAmber;
    return kTeal;
}

COLORREF RiskFill(const string& level) {
    const string normalized = Upper(level);
    if (normalized == "CRITICAL") return kRedSoft;
    if (normalized == "WARNING") return kAmberSoft;
    return kGreenSoft;
}

// Blend `fg` over `bg`; backgrounds are known constants so this stands in for
// alpha blending, which plain GDI does not offer.
COLORREF Blend(COLORREF fg, COLORREF bg, double t) {
    t = max(0.0, min(1.0, t));
    return RGB(
        static_cast<int>(GetRValue(bg) + (GetRValue(fg) - GetRValue(bg)) * t),
        static_cast<int>(GetGValue(bg) + (GetGValue(fg) - GetGValue(bg)) * t),
        static_cast<int>(GetBValue(bg) + (GetBValue(fg) - GetBValue(bg)) * t)
    );
}

Layout BuildLayout(const RECT& client) {
    Layout layout;
    const int width = client.right - client.left;
    const int height = client.bottom - client.top;
    layout.sidebarWidth = width < 1320 ? 168 : 184;
    layout.topbarHeight = height < 820 ? 62 : 68;
    layout.footerHeight = height < 820 ? 60 : 70;
    layout.pad = width < 1320 ? 9 : 12;
    layout.gap = width < 1320 ? 8 : 10;
    layout.content = RECT{
        layout.sidebarWidth + layout.pad,
        layout.topbarHeight + layout.pad,
        client.right - layout.pad,
        client.bottom - layout.footerHeight - layout.pad
    };
    return layout;
}

RECT NavRect(const Layout& layout, int index) {
    const int top = layout.topbarHeight + 48 + index * 48;
    return RECT{8, top, layout.sidebarWidth - 8, top + 40};
}

void DrawNavIcon(HDC hdc, const RECT& bounds, int index, COLORREF color) {
    const int cx = bounds.left + 20;
    const int cy = (bounds.top + bounds.bottom) / 2;
    HPEN pen = CreatePen(PS_SOLID, 2, color);
    HBRUSH hollow = static_cast<HBRUSH>(GetStockObject(HOLLOW_BRUSH));
    const HGDIOBJ oldPen = SelectObject(hdc, pen);
    const HGDIOBJ oldBrush = SelectObject(hdc, hollow);
    if (index == 0) {
        Rectangle(hdc, cx - 7, cy - 6, cx + 7, cy + 6);
        Rule(hdc, cx - 3, cy + 9, cx + 3, cy + 9, color);
    } else if (index == 1) {
        for (int row = -1; row <= 1; ++row) Rule(hdc, cx - 7, cy + row * 6, cx + 7, cy + row * 6, color);
    } else if (index == 2) {
        Ellipse(hdc, cx - 7, cy - 7, cx + 7, cy + 7);
        Rule(hdc, cx, cy - 11, cx, cy - 7, color);
        Rule(hdc, cx, cy + 7, cx, cy + 11, color);
    } else if (index == 3) {
        MoveToEx(hdc, cx, cy - 9, nullptr);
        LineTo(hdc, cx + 8, cy - 5);
        LineTo(hdc, cx + 6, cy + 6);
        LineTo(hdc, cx, cy + 10);
        LineTo(hdc, cx - 6, cy + 6);
        LineTo(hdc, cx - 8, cy - 5);
        LineTo(hdc, cx, cy - 9);
    } else if (index == 4) {
        MoveToEx(hdc, cx - 5, cy - 9, nullptr);
        LineTo(hdc, cx - 2, cy + 2);
        LineTo(hdc, cx - 7, cy + 9);
        LineTo(hdc, cx + 7, cy + 9);
        LineTo(hdc, cx + 2, cy + 2);
        LineTo(hdc, cx + 5, cy - 9);
    } else {
        Ellipse(hdc, cx - 7, cy - 7, cx + 7, cy + 7);
        Ellipse(hdc, cx - 2, cy - 2, cx + 2, cy + 2);
    }
    SelectObject(hdc, oldBrush);
    SelectObject(hdc, oldPen);
    DeleteObject(pen);
}

const char* ViewName(DashboardView view) {
    switch (view) {
    case DashboardView::Overview: return "Overview";
    case DashboardView::Processes: return "Processes";
    case DashboardView::Intelligence: return "Intelligence";
    case DashboardView::Safety: return "Safety";
    case DashboardView::Experiments: return "Experiments";
    case DashboardView::Settings: return "Settings";
    }
    return "Overview";
}

void DrawChrome(HDC hdc, const RECT& client, const Layout& layout, const DashboardUiState& state, DashboardView view,
                const DashboardUiFonts& fonts, const POINT* mouse) {
    Fill(hdc, client, kCanvas);
    Fill(hdc, RECT{0, 0, layout.sidebarWidth, client.bottom}, kSidebar);
    Fill(hdc, RECT{layout.sidebarWidth, 0, client.right, layout.topbarHeight}, kTopbar);
    Rule(hdc, layout.sidebarWidth, 0, layout.sidebarWidth, client.bottom, kBorder);
    Rule(hdc, layout.sidebarWidth, layout.topbarHeight, client.right, layout.topbarHeight, kBorder);

    Text(hdc, RECT{16, 10, layout.sidebarWidth - 8, 38}, "Predictive", kText, fonts.section);
    Text(hdc, RECT{16, 34, layout.sidebarWidth - 8, 56}, "AUTOHEAL", kCyan, fonts.body);

    Text(hdc, RECT{layout.sidebarWidth + 18, 8, layout.sidebarWidth + 400, 39}, ViewName(view), kText, fonts.title);
    Text(hdc, RECT{layout.sidebarWidth + 18, 37, layout.sidebarWidth + 520, 59},
         "Intent-aware performance control center", kMuted, fonts.body);

    const bool actionsLocked = state.actionGlobalDisable || !state.actionExecutionEnabled || !state.onlinePolicyPromoted;
    RECT live{client.right - 410, 13, client.right - 286, layout.topbarHeight - 13};
    Panel(hdc, live, kSurfaceSoft, state.runtime.status == "HEALTHY" ? kTeal : kBorderStrong, 7);
    Fill(hdc, RECT{live.left + 12, live.top + 15, live.left + 19, live.top + 22}, kTeal);
    Text(hdc, RECT{live.left + 27, live.top + 5, live.right - 8, live.bottom - 4}, "LIVE", kText, fonts.section);

    RECT lock{client.right - 274, 10, client.right - 16, layout.topbarHeight - 10};
    Panel(hdc, lock, actionsLocked ? kAmberSoft : kGreenSoft, actionsLocked ? kAmber : kTeal, 7);
    Text(hdc, RECT{lock.left + 14, lock.top + 4, lock.right - 10, lock.bottom - 17},
         actionsLocked ? "ACTIONS LOCKED" : "ACTIONS ARMED", actionsLocked ? kAmber : kTeal, fonts.section);
    Text(hdc, RECT{lock.left + 14, lock.top + 27, lock.right - 10, lock.bottom - 2},
         actionsLocked ? "Shadow learning only" : "Safety gates active", kMuted, fonts.body);

    Text(hdc, RECT{16, layout.topbarHeight + 13, layout.sidebarWidth - 10, layout.topbarHeight + 42},
         "CONTROL CENTER", kFaint, fonts.body);
    const DashboardView views[] = {
        DashboardView::Overview,
        DashboardView::Processes,
        DashboardView::Intelligence,
        DashboardView::Safety,
        DashboardView::Experiments,
        DashboardView::Settings,
    };
    int hoverIndex = -1;
    if (mouse != nullptr) {
        const POINT pt{*mouse};
        for (int index = 0; index < 6; ++index) {
            const RECT nav = NavRect(layout, index);
            if (PtInRect(&nav, pt)) hoverIndex = index;
        }
    }
    for (int index = 0; index < 6; ++index) {
        const RECT nav = NavRect(layout, index);
        const bool active = view == views[index];
        const bool hovered = hoverIndex == index && !active;
        if (active) {
            Panel(hdc, nav, RGB(12, 48, 64), RGB(28, 102, 126), 6);
            Fill(hdc, RECT{nav.left, nav.top + 5, nav.left + 3, nav.bottom - 5}, kCyan);
        } else if (hovered) {
            Panel(hdc, nav, RGB(16, 33, 45), RGB(34, 58, 72), 6);
        }
        DrawNavIcon(hdc, nav, index, active ? kCyan : hovered ? kText : kMuted);
        Text(hdc, RECT{nav.left + 42, nav.top, nav.right - 8, nav.bottom},
             ViewName(views[index]), active || hovered ? kText : kMuted, fonts.body);
    }

    const int statusTop = min(static_cast<int>(client.bottom) - layout.footerHeight - 152, layout.topbarHeight + 360);
    Text(hdc, RECT{16, statusTop, layout.sidebarWidth - 10, statusTop + 24}, "THIS DEVICE", kFaint, fonts.body);
    Text(hdc, RECT{16, statusTop + 28, layout.sidebarWidth - 10, statusTop + 50},
         state.performanceMode, kText, fonts.section);
    Text(hdc, RECT{16, statusTop + 55, layout.sidebarWidth - 10, statusTop + 77},
         "Foreground: " + state.system.intent.foregroundProcess, kMuted, fonts.body);
    Text(hdc, RECT{16, statusTop + 80, layout.sidebarWidth - 10, statusTop + 102},
         "Workload: " + string(ToString(state.qoe.workload)), kMuted, fonts.body);
    Text(hdc, RECT{16, statusTop + 105, layout.sidebarWidth - 10, statusTop + 127},
         "Processes: " + to_string(state.system.processCount), kMuted, fonts.body);
}

void DrawSparkline(HDC hdc, const RECT& bounds, const deque<double>& history, COLORREF color, double maximum = 100.0,
                   double fill = 0.0) {
    if (history.size() < 2) return;
    const int width = max(1, static_cast<int>(bounds.right - bounds.left));
    const int height = max(1, static_cast<int>(bounds.bottom - bounds.top));
    vector<POINT> points(history.size());
    for (size_t index = 0; index < history.size(); ++index) {
        points[index].x = bounds.left + static_cast<int>(index * width / (history.size() - 1));
        const double normalized = Clamp(history[index], 0.0, maximum) / maximum;
        points[index].y = bounds.bottom - static_cast<int>(normalized * height);
    }
    if (fill > 0.0) {
        vector<POINT> polygon = points;
        polygon.push_back(POINT{points.back().x, bounds.bottom - 1});
        polygon.push_back(POINT{points.front().x, bounds.bottom - 1});
        HBRUSH brush = CreateSolidBrush(Blend(color, kSurface, fill));
        const HGDIOBJ oldBrush = SelectObject(hdc, brush);
        const HGDIOBJ oldPen = SelectObject(hdc, GetStockObject(NULL_PEN));
        Polygon(hdc, polygon.data(), static_cast<int>(polygon.size()));
        SelectObject(hdc, oldPen);
        SelectObject(hdc, oldBrush);
        DeleteObject(brush);
    }
    HPEN pen = CreatePen(PS_SOLID, 2, color);
    const HGDIOBJ old = SelectObject(hdc, pen);
    Polyline(hdc, points.data(), static_cast<int>(points.size()));
    SelectObject(hdc, old);
    DeleteObject(pen);
    const POINT last = points.back();
    const HGDIOBJ oldPen = SelectObject(hdc, GetStockObject(NULL_PEN));
    HBRUSH dot = CreateSolidBrush(color);
    const HGDIOBJ oldBrush = SelectObject(hdc, dot);
    Ellipse(hdc, last.x - 3, last.y - 3, last.x + 3, last.y + 3);
    SelectObject(hdc, oldBrush);
    SelectObject(hdc, oldPen);
    DeleteObject(dot);
}

void DrawMetric(HDC hdc, const RECT& bounds, const string& label, const string& value, const string& note,
                const deque<double>& history, COLORREF accent, const DashboardUiFonts& fonts, double maximum = 100.0) {
    Panel(hdc, bounds, kSurface, kBorder, 7);
    ClipGuard clip(hdc, bounds);
    Fill(hdc, RECT{bounds.left, bounds.top, bounds.left + 3, bounds.bottom}, accent);
    Text(hdc, RECT{bounds.left + 14, bounds.top + 8, bounds.right - 8, bounds.top + 26}, label, kMuted, fonts.body);
    Text(hdc, RECT{bounds.left + 14, bounds.top + 22, bounds.right - 8, bounds.top + 60}, value, kText, fonts.value);
    const RECT sparkBand{bounds.left + 14, bounds.top + 62, bounds.right - 12, bounds.bottom - 28};
    if (RectVisible(sparkBand)) {
        DrawSparkline(hdc, sparkBand, history, accent, maximum, 0.22);
    }
    Text(hdc, RECT{bounds.left + 14, bounds.bottom - 24, bounds.right - 8, bounds.bottom - 6}, note, kFaint, fonts.body);
}

void DrawTitle(HDC hdc, const RECT& panel, const string& title, const string& subtitle, const DashboardUiFonts& fonts) {
    Text(hdc, RECT{panel.left + 14, panel.top + 8, panel.right - 12, panel.top + 34}, title, kText, fonts.section);
    if (!subtitle.empty()) {
        Text(hdc, RECT{panel.left + 14, panel.top + 31, panel.right - 12, panel.top + 54}, subtitle, kMuted, fonts.body);
    }
}

void DrawChart(HDC hdc, const RECT& bounds, const DashboardUiState& state, const DashboardUiFonts& fonts) {
    Panel(hdc, bounds, kSurface, kBorder, 7);
    DrawTitle(hdc, bounds, "System activity", "Last 30 samples  |  measured", fonts);
    const struct { const char* label; COLORREF color; } legend[] = {
        {"CPU", kCyan}, {"MEMORY", kTeal}, {"DISK FREE", kAmber},
    };
    int legendX = bounds.right - 14;
    for (int index = 2; index >= 0; --index) {
        const string label = legend[index].label;
        SIZE textSize{};
        const HGDIOBJ oldFont = SelectObject(hdc, fonts.body);
        GetTextExtentPoint32A(hdc, label.c_str(), static_cast<int>(label.size()), &textSize);
        SelectObject(hdc, oldFont);
        legendX -= textSize.cx;
        Text(hdc, RECT{legendX, bounds.top + 8, legendX + textSize.cx + 2, bounds.top + 30}, label, kMuted, fonts.body);
        legendX -= 14;
        Fill(hdc, RECT{legendX, bounds.top + 14, legendX + 8, bounds.top + 22}, legend[index].color);
        legendX -= 20;
    }
    RECT chart{bounds.left + 42, bounds.top + 60, bounds.right - 14, bounds.bottom - 20};
    for (int index = 0; index <= 4; ++index) {
        const int y = chart.top + index * (chart.bottom - chart.top) / 4;
        Rule(hdc, chart.left, y, chart.right, y, RGB(28, 48, 61));
        Text(hdc, RECT{bounds.left + 6, y - 10, chart.left - 5, y + 10},
             to_string(100 - index * 25), kFaint, fonts.body, DT_RIGHT | DT_SINGLELINE | DT_VCENTER);
    }
    DrawSparkline(hdc, chart, state.cpuHistory, kCyan, 100.0, 0.10);
    DrawSparkline(hdc, chart, state.memoryHistory, kTeal, 100.0, 0.10);
    DrawSparkline(hdc, chart, state.diskHistory, kAmber, 100.0, 0.10);
}

vector<ProcessSnapshot> RankedProcesses(const DashboardUiState& state) {
    vector<ProcessSnapshot> rows = state.processes;
    sort(rows.begin(), rows.end(), [](const ProcessSnapshot& left, const ProcessSnapshot& right) {
        const double leftRank = left.expectedGainMB + left.wasteScore * 2.0 + left.cpuPercent * 4.0;
        const double rightRank = right.expectedGainMB + right.wasteScore * 2.0 + right.cpuPercent * 4.0;
        return leftRank > rightRank;
    });
    if (rows.size() > 12) rows.resize(12);
    return rows;
}

void DrawProcessTable(HDC hdc, const RECT& bounds, const DashboardUiState& state, const DashboardUiFonts& fonts, int maximumRows) {
    Panel(hdc, bounds, kSurface, kBorder, 7);
    DrawTitle(hdc, bounds, "Process opportunities", "Ranked by pressure, waste, safety, and expected gain", fonts);
    const int tableTop = bounds.top + 58;
    const int rowHeight = 25;
    Fill(hdc, RECT{bounds.left + 1, tableTop, bounds.right - 1, tableTop + rowHeight}, kSurfaceRaised);
    const int width = bounds.right - bounds.left - 28;
    const int x0 = bounds.left + 14;
    const int columns[] = {0, 27, 43, 53, 63, 73, 81, 89};
    const char* labels[] = {"PROCESS", "ROLE", "CPU", "RAM", "CRIT", "SAFETY", "GAIN", "RECOMMENDATION"};
    for (int index = 0; index < 8; ++index) {
        const int left = x0 + width * columns[index] / 100;
        const int right = index == 7 ? bounds.right - 10 : x0 + width * columns[index + 1] / 100 - 4;
        Text(hdc, RECT{left, tableTop, right, tableTop + rowHeight}, labels[index], kMuted, fonts.body);
    }

    const vector<ProcessSnapshot> rows = RankedProcesses(state);
    const int availableRows = max(0, (static_cast<int>(bounds.bottom) - tableTop - rowHeight - 8) / rowHeight);
    const int count = min({maximumRows, availableRows, static_cast<int>(rows.size())});
    for (int row = 0; row < count; ++row) {
        const ProcessSnapshot& process = rows[row];
        const int y = tableTop + rowHeight * (row + 1);
        if ((row % 2) != 0) Fill(hdc, RECT{bounds.left + 1, y, bounds.right - 1, y + rowHeight}, kSurfaceSoft);
        if (row + 1 < count) {
            Rule(hdc, bounds.left + 8, y + rowHeight, bounds.right - 8, y + rowHeight, RGB(21, 37, 49));
        }
        const string criticality = process.isForeground || process.matchesUserIntent ? "HIGH" :
            (process.isRecentlyActive || process.importanceScore >= 70.0 ? "MED" : "LOW");
        const string values[] = {
            process.name,
            DisplayToken(process.category),
            Number(process.cpuPercent, 1) + "%",
            Memory(process.workingSetMB),
            criticality,
            DisplayToken(process.safety),
            Memory(process.expectedGainMB),
            DisplayToken(process.recommendation),
        };
        for (int column = 0; column < 8; ++column) {
            const int left = x0 + width * columns[column] / 100;
            const int right = column == 7 ? bounds.right - 10 : x0 + width * columns[column + 1] / 100 - 4;
            COLORREF color = column == 5 ? (Upper(process.safety).find("SAFE") != string::npos ? kTeal : kAmber) : kText;
            if (process.isForeground && column == 0) color = kCyan;
            Text(hdc, RECT{left, y, right, y + rowHeight}, values[column], color, fonts.body);
        }
    }
    if (rows.empty()) {
        Text(hdc, RECT{bounds.left + 14, tableTop + 38, bounds.right - 14, tableTop + 70},
             "Collecting process intelligence...", kMuted, fonts.body);
    }
}

void InfoRow(HDC hdc, const RECT& panel, int y, const string& label, const string& value,
             const DashboardUiFonts& fonts, COLORREF valueColor = kText) {
    Text(hdc, RECT{panel.left + 14, y, panel.left + 150, y + 22}, label, kMuted, fonts.body);
    Text(hdc, RECT{panel.left + 148, y, panel.right - 14, y + 22}, value, valueColor, fonts.body);
}

void DrawOpportunity(HDC hdc, const RECT& bounds, const DashboardUiState& state, const DashboardUiFonts& fonts) {
    const bool blocked = !state.onlinePolicy.eligible || state.actionGlobalDisable || !state.actionExecutionEnabled;
    Panel(hdc, bounds, kSurface, blocked ? kAmber : kTeal, 7);
    ClipGuard clip(hdc, bounds);
    // Title stays clear of the status chip pinned to the panel's top-right corner.
    Text(hdc, RECT{bounds.left + 14, bounds.top + 8, bounds.right - 100, bounds.top + 34},
         "Optimization opportunity", kText, fonts.section);
    Text(hdc, RECT{bounds.left + 14, bounds.top + 31, bounds.right - 100, bounds.top + 54},
         "Shadow recommendation - not executed", kMuted, fonts.body);
    RECT status{bounds.right - 88, bounds.top + 9, bounds.right - 12, bounds.top + 34};
    Panel(hdc, status, blocked ? kAmberSoft : kGreenSoft, blocked ? kAmber : kTeal, 5);
    Text(hdc, status, blocked ? "LOCKED" : "ELIGIBLE", blocked ? kAmber : kTeal, fonts.body,
         DT_CENTER | DT_SINGLELINE | DT_VCENTER);

    const int footerTop = bounds.bottom - OpportunityFooterHeight();
    const int contentBottom = footerTop - 8;

    int y = bounds.top + 56;
    Text(hdc, RECT{bounds.left + 14, y, bounds.right - 14, y + 18},
         "RECOMMENDED REVERSIBLE ACTION", kFaint, fonts.body);
    y += 20;
    Text(hdc, RECT{bounds.left + 14, y, bounds.right - 14, y + 30},
         Upper(DisplayToken(state.recommendedAction)), kText, fonts.section);
    y += 32;

    const tuple<const char*, string, COLORREF> rows[] = {
        {"Target", state.actionTarget, kText},
        {"Expected gain", Memory(state.expectedGainMB) + " estimated", kCyan},
        {"Confidence", Percent(state.actionConfidence), kText},
        {"Safety gate", DisplayToken(state.safetyGate), blocked ? kAmber : kTeal},
    };
    const int whyReserve = 18 + 36;
    const int rowsSpace = contentBottom - y - whyReserve;
    const int rowCount = max(1, min(static_cast<int>(sizeof(rows) / sizeof(rows[0])), rowsSpace / 24));
    for (int index = 0; index < rowCount; ++index) {
        InfoRow(hdc, bounds, y, get<0>(rows[index]), get<1>(rows[index]), fonts, get<2>(rows[index]));
        y += 24;
    }

    if (contentBottom - y >= 20) {
        Rule(hdc, bounds.left + 14, y + 2, bounds.right - 14, y + 2);
        y += 10;
        Text(hdc, RECT{bounds.left + 14, y, bounds.right - 14, y + 18}, "WHY THIS ACTION", kFaint, fonts.body);
        y += 18;
        RECT textWidth{bounds.left + 14, 0, bounds.right - 14, 0};
        string whyText = state.rootCauseDetail;
        HGDIOBJ measureFont = SelectObject(hdc, fonts.body);
        DrawTextA(hdc, whyText.c_str(), static_cast<int>(whyText.size()), &textWidth,
                  DT_LEFT | DT_WORDBREAK | DT_CALCRECT | DT_NOPREFIX);
        SelectObject(hdc, measureFont);
        const int whyBottom = min(contentBottom - 18, y + static_cast<int>(textWidth.bottom - textWidth.top));
        Text(hdc, RECT{bounds.left + 14, y, bounds.right - 14, max(y + 18, whyBottom)},
             whyText, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
        Text(hdc, RECT{bounds.left + 14, max(y + 18, whyBottom), bounds.right - 14, contentBottom},
             "Blocked: " + state.blockedReason, blocked ? kAmber : kMuted, fonts.body,
             DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    Rule(hdc, bounds.left + 14, footerTop - 6, bounds.right - 14, footerTop - 6);
    Text(hdc, RECT{bounds.left + 14, footerTop, bounds.right - 14, footerTop + 24},
         "Execution is disabled by default", kAmber, fonts.section);
    Text(hdc, RECT{bounds.left + 14, footerTop + 24, bounds.right - 14, footerTop + 44},
         "No process has been changed", kMuted, fonts.body);
}

void DrawFooter(HDC hdc, const RECT& client, const Layout& layout, const DashboardUiState& state, const DashboardUiFonts& fonts) {
    RECT footer{layout.sidebarWidth, client.bottom - layout.footerHeight, client.right, client.bottom};
    Fill(hdc, footer, kTopbar);
    Rule(hdc, footer.left, footer.top, footer.right, footer.top, kBorder);
    const int width = footer.right - footer.left;
    const int cellWidth = width / 7;
    const string labels[] = {"POLICY MODE", "MODEL", "BASELINE", "BENCHMARK", "DATABASE", "AGENT", "TELEMETRY"};
    const string values[] = {
        state.policyMode,
        state.modelVersion,
        state.baseline.ready ? "READY" : "LEARNING",
        "NO CLAIM",
        state.storageReady ? "SQLITE OK" : "OFFLINE",
        state.agent.trayIconReady ? "RUNNING" : "DASHBOARD",
        state.runtime.status,
    };
    const COLORREF colors[] = {kCyan, kText, state.baseline.ready ? kTeal : kAmber, kMuted,
                               state.storageReady ? kTeal : kRed, state.agent.trayIconReady ? kTeal : kMuted,
                               state.runtime.status == "HEALTHY" ? kTeal : kAmber};
    for (int index = 0; index < 7; ++index) {
        const int left = footer.left + index * cellWidth;
        if (index > 0) Rule(hdc, left, footer.top + 10, left, footer.bottom - 10, kBorder);
        Text(hdc, RECT{left + 12, footer.top + 7, left + cellWidth - 8, footer.top + 29}, labels[index], kFaint, fonts.body);
        Fill(hdc, RECT{left + 12, footer.top + 40, left + 18, footer.top + 46}, colors[index]);
        Text(hdc, RECT{left + 24, footer.top + 28, left + cellWidth - 8, footer.bottom - 7}, values[index], colors[index], fonts.section);
    }
}

void DrawOverview(HDC hdc, const Layout& layout, const DashboardUiState& state, const DashboardUiFonts& fonts) {
    const RECT area = layout.content;
    const int width = static_cast<int>(area.right - area.left);
    const int height = static_cast<int>(area.bottom - area.top);
    const int summaryHeight = OverviewSummaryHeight(height);
    const int metricHeight = OverviewMetricHeight(height);
    RECT summary{area.left, area.top, area.right, area.top + summaryHeight};
    Panel(hdc, summary, RiskFill(state.riskLevel), RiskAccent(state.riskLevel), 7);
    Text(hdc, RECT{summary.left + 14, summary.top + 6, summary.left + 190, summary.bottom - 4},
         "SYSTEM " + state.riskLevel, RiskAccent(state.riskLevel), fonts.section);
    Text(hdc, RECT{summary.left + 195, summary.top + 6, summary.right - 320, summary.bottom - 4},
         state.decisionSummary, kText, fonts.body);
    Text(hdc, RECT{summary.right - 305, summary.top + 6, summary.right - 14, summary.bottom - 4},
         "Risk " + Percent(state.riskScore) + "  |  AI " + Percent(state.aiProbability) + "  |  " + state.aiSource,
         kMuted, fonts.body, DT_RIGHT | DT_SINGLELINE | DT_VCENTER);

    const int metricTop = summary.bottom + layout.gap;
    const int metricGap = layout.gap;
    const int metricWidth = (width - metricGap * 3) / 4;
    RECT metricBounds[4];
    for (int index = 0; index < 4; ++index) {
        metricBounds[index] = RECT{area.left + index * (metricWidth + metricGap), metricTop,
                                   area.left + index * (metricWidth + metricGap) + metricWidth, metricTop + metricHeight};
    }
    DrawMetric(hdc, metricBounds[0], "CPU", Percent(state.system.cpuUsage), "Measured now", state.cpuHistory, kCyan, fonts);
    DrawMetric(hdc, metricBounds[1], "MEMORY", Percent(state.system.memoryUsage),
               Memory(state.system.availableMemoryMB) + " available", state.memoryHistory, kTeal, fonts);
    DrawMetric(hdc, metricBounds[2], "DISK FREE", Percent(state.system.diskFree), "Measured on system drive", state.diskHistory, kAmber, fonts);
    const bool latencyAvailable = state.qoe.inputAvailable && state.qoe.inputResponseMs > 0.0;
    DrawMetric(hdc, metricBounds[3], latencyAvailable ? "FOREGROUND RESPONSE" : "NETWORK",
               latencyAvailable ? Number(state.qoe.inputResponseMs, 0) + " ms" : Rate(state.system.netDownKBps),
               latencyAvailable ? "Input response proxy" : "Download rate", state.latencyHistory,
               latencyAvailable ? kBlue : kCyan, fonts, latencyAvailable ? 500.0 : 1024.0);

    const int bodyTop = OverviewBodyTop(area, layout.gap);
    const int rightWidth = max(300, min(365, width / 3));
    const int leftRight = area.right - rightWidth - layout.gap;
    RECT chart{area.left, bodyTop, leftRight, bodyTop + max(190, static_cast<int>(area.bottom - bodyTop) * 52 / 100)};
    RECT table{area.left, chart.bottom + layout.gap, leftRight, area.bottom};
    RECT opportunity{leftRight + layout.gap, bodyTop, area.right, area.bottom};
    DrawChart(hdc, chart, state, fonts);
    DrawProcessTable(hdc, table, state, fonts, 7);
    DrawOpportunity(hdc, opportunity, state, fonts);
}

void DrawProcesses(HDC hdc, const Layout& layout, const DashboardUiState& state, const DashboardUiFonts& fonts) {
    const RECT area = layout.content;
    const int width = static_cast<int>(area.right - area.left);
    const int topHeight = 92;
    const int gap = layout.gap;
    const int cardWidth = (width - gap * 2) / 3;
    const string topName = state.system.topProcess.name;
    const string foreground = state.system.intent.foregroundProcess;
    const string candidate = state.autopilot.primaryTarget.empty() ? "system" : state.autopilot.primaryTarget;
    const string labels[] = {"FOREGROUND PROTECTED", "TOP PRESSURE PROCESS", "BEST SAFE CANDIDATE"};
    const string values[] = {foreground, topName, candidate};
    const string notes[] = {state.system.intent.appKind, state.system.topProcess.reason, state.autopilot.primaryAction};
    const COLORREF colors[] = {kTeal, kAmber, kCyan};
    for (int index = 0; index < 3; ++index) {
        RECT card{area.left + index * (cardWidth + gap), area.top,
                  area.left + index * (cardWidth + gap) + cardWidth, area.top + topHeight};
        Panel(hdc, card, kSurface, kBorder, 7);
        Fill(hdc, RECT{card.left, card.top, card.left + 3, card.bottom}, colors[index]);
        Text(hdc, RECT{card.left + 14, card.top + 8, card.right - 10, card.top + 31}, labels[index], kMuted, fonts.body);
        Text(hdc, RECT{card.left + 14, card.top + 31, card.right - 10, card.top + 59}, values[index], kText, fonts.section);
        Text(hdc, RECT{card.left + 14, card.top + 62, card.right - 10, card.bottom - 6}, notes[index], kFaint, fonts.body);
    }
    const int bodyTop = area.top + topHeight + gap;
    const int inspectorWidth = max(290, width / 4);
    RECT table{area.left, bodyTop, area.right - inspectorWidth - gap, area.bottom};
    RECT inspector{table.right + gap, bodyTop, area.right, area.bottom};
    DrawProcessTable(hdc, table, state, fonts, 14);
    Panel(hdc, inspector, kSurface, kBorder, 7);
    ClipGuard clip(hdc, inspector);
    DrawTitle(hdc, inspector, "Process intelligence", "Selected pressure candidate", fonts);
    Text(hdc, RECT{inspector.left + 14, inspector.top + 58, inspector.right - 14, inspector.top + 90},
         state.system.topProcess.name, kText, fonts.section);
    const tuple<const char*, string, COLORREF> rows[] = {
        {"PID", to_string(state.system.topProcess.pid), kText},
        {"Category", DisplayToken(state.system.topProcess.category), kText},
        {"CPU", Number(state.system.topProcess.cpuPercent, 1) + "%", kText},
        {"Working set", Memory(state.system.topProcess.memoryMB), kText},
        {"Private RAM", Memory(state.system.topProcess.privateMemoryMB), kText},
        {"Waste score", Number(state.system.topProcess.wasteScore, 0), kText},
        {"Safety", DisplayToken(state.system.topProcess.safety), kAmber},
        {"Expected gain", Memory(state.system.topProcess.expectedGainMB) + " estimated", kCyan},
    };
    int y = inspector.top + 100;
    for (const auto& row : rows) {
        InfoRow(hdc, inspector, y, get<0>(row), get<1>(row), fonts, get<2>(row));
        y += 24;
    }
    const int footerTop = inspector.bottom - 62;
    if (footerTop - 10 > y) {
        Rule(hdc, inspector.left + 14, y + 6, inspector.right - 14, y + 6);
        Text(hdc, RECT{inspector.left + 14, y + 14, inspector.right - 14, y + 32}, "REASONING", kFaint, fonts.body);
        Text(hdc, RECT{inspector.left + 14, y + 34, inspector.right - 14, footerTop - 12},
             state.system.topProcess.reason, kText, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }
    Text(hdc, RECT{inspector.left + 14, footerTop + 4, inspector.right - 14, footerTop + 28},
         "No process changes executed", kAmber, fonts.section);
    Text(hdc, RECT{inspector.left + 14, footerTop + 30, inspector.right - 14, inspector.bottom - 8},
         "Recommendations remain reversible and locked", kMuted, fonts.body);
}

void DrawIntelligence(HDC hdc, const Layout& layout, const DashboardUiState& state, const DashboardUiFonts& fonts) {
    const RECT area = layout.content;
    const int gap = layout.gap;
    const int width = static_cast<int>(area.right - area.left);
    const int col = (width - gap * 2) / 3;
    const int topHeight = max(255, static_cast<int>(area.bottom - area.top) / 2);
    RECT risk{area.left, area.top, area.left + col, area.top + topHeight};
    RECT decision{risk.right + gap, area.top, risk.right + gap + col, area.top + topHeight};
    RECT qoe{decision.right + gap, area.top, area.right, area.top + topHeight};

    Panel(hdc, risk, kSurface, RiskAccent(state.riskLevel), 7);
    {
        ClipGuard clip(hdc, risk);
        DrawTitle(hdc, risk, "AI risk model", "State prediction and reliability", fonts);
        Label(hdc, risk.left + 14, risk.top + 54, 130, "RISK", fonts);
        Value(hdc, risk.left + 14, risk.top + 72, 150, Percent(state.aiProbability), fonts, RiskAccent(state.riskLevel));
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Confidence", Percent(state.aiConfidence), kText},
            {"Source", state.aiSource, state.aiSource == "MODEL" ? kTeal : kAmber},
            {"Class", state.aiClass, kText},
            {"Features", to_string(state.modelFeatureCount), kText},
        };
        int y = risk.top + 122;
        for (const auto& row : rows) {
            InfoRow(hdc, risk, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Text(hdc, RECT{risk.left + 14, y + 4, risk.right - 14, risk.bottom - 10},
             state.aiReason, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    Panel(hdc, decision, kSurface, kBorder, 7);
    {
        ClipGuard clip(hdc, decision);
        DrawTitle(hdc, decision, "Decision engine", "Deterministic risk and root cause", fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Risk", Percent(state.riskScore), RiskAccent(state.riskLevel)},
            {"Anomaly", Percent(state.anomalyScore), kText},
            {"Pressure", Percent(state.pressureScore), kText},
            {"Root cause", DisplayToken(state.rootCause), kAmber},
            {"Action", DisplayToken(state.recommendedAction), kCyan},
        };
        int y = decision.top + 62;
        for (const auto& row : rows) {
            InfoRow(hdc, decision, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Text(hdc, RECT{decision.left + 14, y + 6, decision.right - 14, decision.bottom - 10},
             state.rootCauseDetail, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    Panel(hdc, qoe, kSurface, kBorder, 7);
    {
        ClipGuard clip(hdc, qoe);
        DrawTitle(hdc, qoe, "Foreground QoE", "User-facing performance signals", fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Workload", DisplayToken(ToString(state.qoe.workload)), kCyan},
            {"Input response", state.qoe.inputAvailable ? Number(state.qoe.inputResponseMs, 0) + " ms" : "Unavailable", kText},
            {"Page reads", state.qoe.pageReadAvailable ? Number(state.qoe.systemPageReadsPerSecond, 1) + "/s" : "Unavailable", kText},
            {"Disk queue", state.qoe.diskQueueAvailable ? Number(state.qoe.diskQueueLength, 2) : "Unavailable", kText},
            {"Overhead", Number(state.qoe.collectionOverheadMs, 2) + " ms", state.qoe.withinOverheadBudget ? kTeal : kAmber},
            {"Critical graph", to_string(state.criticality.nodes.size()) + " nodes", kText},
        };
        int y = qoe.top + 62;
        for (const auto& row : rows) {
            InfoRow(hdc, qoe, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Text(hdc, RECT{qoe.left + 14, y + 6, qoe.right - 14, qoe.bottom - 10},
             state.qoe.availability, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    const int lowerTop = risk.bottom + gap;
    const int lowerWidth = (width - gap) / 2;
    RECT shadow{area.left, lowerTop, area.left + lowerWidth, area.bottom};
    RECT baseline{shadow.right + gap, lowerTop, area.right, area.bottom};

    Panel(hdc, shadow, kSurface, kCyan, 7);
    {
        ClipGuard clip(hdc, shadow);
        DrawTitle(hdc, shadow, "Action-impact learning", "Contextual policy operates in shadow mode", fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Policy", state.shadowPolicy.policyVersion, kText},
            {"Mode", state.shadowPolicy.mode, kCyan},
            {"Would act", state.shadowPolicy.wouldAct ? "YES" : "NO", state.shadowPolicy.wouldAct ? kAmber : kTeal},
            {"Expected reward", Number(state.shadowPolicy.expectedReward, 3), kText},
            {"Uncertainty", Number(state.shadowPolicy.uncertainty, 3), kText},
            {"Lower bound", Number(state.shadowPolicy.lowerConfidenceBound, 3), kText},
        };
        int y = shadow.top + 60;
        for (const auto& row : rows) {
            InfoRow(hdc, shadow, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Text(hdc, RECT{shadow.left + 14, y + 6, shadow.right - 14, shadow.bottom - 10},
             state.shadowPolicy.reason, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    Panel(hdc, baseline, kSurface, state.baseline.ready ? kTeal : kAmber, 7);
    {
        ClipGuard clip(hdc, baseline);
        DrawTitle(hdc, baseline, "Per-device baseline", "Learns what is normal for this hardware", fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Status", DisplayToken(state.baseline.status), state.baseline.ready ? kTeal : kAmber},
            {"Samples", to_string(state.baseline.sampleCount), kText},
            {"Confidence", Percent(state.baseline.confidence), kText},
            {"Dominant drift", DisplayToken(state.baseline.dominantMetric), kText},
            {"Anomaly", Percent(state.baseline.anomalyScore), kText},
            {"Baselines", Percent(state.baseline.cpuMean) + "  /  " + Percent(state.baseline.memoryMean), kText},
        };
        int y = baseline.top + 60;
        for (const auto& row : rows) {
            InfoRow(hdc, baseline, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Text(hdc, RECT{baseline.left + 14, y + 6, baseline.right - 14, baseline.bottom - 10},
             state.baseline.summary, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }
}

void DrawGate(HDC hdc, const RECT& panel, int y, const string& label, bool passed, const DashboardUiFonts& fonts) {
    Fill(hdc, RECT{panel.left + 14, y + 6, panel.left + 22, y + 14}, passed ? kTeal : kAmber);
    Text(hdc, RECT{panel.left + 31, y, panel.right - 100, y + 22}, label, kText, fonts.body);
    RECT pill{panel.right - 88, y - 1, panel.right - 14, y + 21};
    Panel(hdc, pill, passed ? kGreenSoft : kAmberSoft, passed ? kTeal : kAmber, 9);
    Text(hdc, pill, passed ? "PASS" : "BLOCK", passed ? kTeal : kAmber, fonts.body,
         DT_CENTER | DT_SINGLELINE | DT_VCENTER);
}

void DrawSafety(HDC hdc, const Layout& layout, const DashboardUiState& state, const DashboardUiFonts& fonts) {
    const RECT area = layout.content;
    const int gap = layout.gap;
    const int width = static_cast<int>(area.right - area.left);
    const int leftWidth = width * 44 / 100;
    const int lockHeight = 170;
    RECT lock{area.left, area.top, area.left + leftWidth, area.top + lockHeight};
    Panel(hdc, lock, kAmberSoft, kAmber, 7);
    {
        ClipGuard clip(hdc, lock);
        DrawTitle(hdc, lock, "Safety lock is ON", "Real resource actions remain disabled", fonts);
        Text(hdc, RECT{lock.left + 14, lock.top + 62, lock.right - 14, lock.top + 96},
             "NO PROCESS HAS BEEN CHANGED", kAmber, fonts.section);
        Text(hdc, RECT{lock.left + 14, lock.top + 100, lock.right - 14, lock.bottom - 10},
             "Configuration, promotion evidence, deterministic gates, allowlisting, and approval must pass before execution.",
             kText, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    RECT gate{lock.right + gap, area.top, area.right, area.top + lockHeight};
    Panel(hdc, gate, kSurface, kBorder, 7);
    {
        ClipGuard clip(hdc, gate);
        DrawTitle(hdc, gate, "Execution gates", "Independent locks cannot be bypassed by AI", fonts);
        DrawGate(hdc, gate, gate.top + 58, "Execution switch enabled", state.actionExecutionEnabled, fonts);
        DrawGate(hdc, gate, gate.top + 82, "Global safety lock released", !state.actionGlobalDisable, fonts);
        DrawGate(hdc, gate, gate.top + 106, "Online policy promoted", state.onlinePolicyPromoted, fonts);
        DrawGate(hdc, gate, gate.top + 130, "Current decision eligible", state.onlinePolicy.eligible, fonts);
    }

    const int bodyTop = lock.bottom + gap;
    const int bodyWidth = (width - gap * 2) / 3;
    RECT policy{area.left, bodyTop, area.left + bodyWidth, area.bottom};
    RECT plan{policy.right + gap, bodyTop, policy.right + gap + bodyWidth, area.bottom};
    RECT verify{plan.right + gap, bodyTop, area.right, area.bottom};

    Panel(hdc, policy, kSurface, state.safetyPolicy.executionEligible ? kTeal : kAmber, 7);
    {
        ClipGuard clip(hdc, policy);
        DrawTitle(hdc, policy, "Deterministic safety policy", state.safetyPolicy.reasonCode, fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Level", DisplayToken(state.safetyPolicy.levelName), kAmber},
            {"Score", Percent(state.safetyPolicy.policyScore), kText},
            {"Required", Percent(state.safetyPolicy.minimumRequiredScore), kText},
            {"Target", state.safetyPolicy.targetName, kText},
            {"Protected", state.safetyPolicy.targetProtected ? "YES" : "NO", state.safetyPolicy.targetProtected ? kAmber : kTeal},
            {"Approval", state.safetyPolicy.requiresApproval ? "REQUIRED" : "NOT REQUIRED", kText},
        };
        int y = policy.top + 62;
        for (const auto& row : rows) {
            InfoRow(hdc, policy, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Text(hdc, RECT{policy.left + 14, y + 8, policy.right - 14, policy.bottom - 10},
             state.safetyPolicy.reason, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    Panel(hdc, plan, kSurface, kBorder, 7);
    {
        ClipGuard clip(hdc, plan);
        DrawTitle(hdc, plan, "Dry-run action plan", state.healPlan.executionMode, fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Status", DisplayToken(state.healPlan.status), kText},
            {"Action", DisplayToken(state.healPlan.actionName), kCyan},
            {"Target", state.healPlan.targetName, kText},
            {"Readiness", Percent(state.healPlan.readinessScore), kText},
            {"Expected gain", Memory(state.healPlan.expectedGainMB) + " estimated", kText},
        };
        int y = plan.top + 62;
        for (const auto& row : rows) {
            InfoRow(hdc, plan, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        const int blockedTop = plan.bottom - 44;
        const int preTop = y + 6;
        const int rollbackTop = preTop + 48;
        Text(hdc, RECT{plan.left + 14, preTop, plan.right - 14, preTop + 44},
             "Pre-check: " + state.healPlan.preCheck, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
        Text(hdc, RECT{plan.left + 14, max(rollbackTop, blockedTop - 48), plan.right - 14, blockedTop - 6},
             "Rollback: " + state.healPlan.rollbackPlan, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
        Text(hdc, RECT{plan.left + 14, blockedTop, plan.right - 14, plan.bottom - 10},
             state.healPlan.blockedReason, kAmber, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    Panel(hdc, verify, kSurface, kBorder, 7);
    {
        ClipGuard clip(hdc, verify);
        DrawTitle(hdc, verify, "Outcome verification", "Estimates and measurements never mix", fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Status", DisplayToken(state.healVerification.status), kText},
            {"Mode", DisplayToken(state.healVerification.mode), kAmber},
            {"Before risk", Percent(state.healVerification.riskBefore), kText},
            {"After estimate", Percent(state.healVerification.riskAfterEstimate), kCyan},
            {"Observation", to_string(state.healVerification.observationWindowSeconds) + " sec", kText},
        };
        int y = verify.top + 62;
        for (const auto& row : rows) {
            InfoRow(hdc, verify, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        const int evidenceBottom = verify.bottom - 92;
        Text(hdc, RECT{verify.left + 14, y + 6, verify.right - 14, max(y + 40, evidenceBottom)},
             state.healVerification.evidence, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
        Rule(hdc, verify.left + 14, verify.bottom - 84, verify.right - 14, verify.bottom - 84);
        Text(hdc, RECT{verify.left + 14, verify.bottom - 76, verify.right - 14, verify.bottom - 52},
             "QUICK RESTORE: " + Upper(DisplayToken(state.agent.quickRestoreStatus)), kCyan, fonts.section);
        Text(hdc, RECT{verify.left + 14, verify.bottom - 48, verify.right - 14, verify.bottom - 12},
             state.agent.quickRestoreAvailable ? "Available for executed reversible actions" : "No executed actions to restore",
             kMuted, fonts.body);
    }
}

void DrawExperiments(HDC hdc, const Layout& layout, const DashboardUiState& state, const DashboardUiFonts& fonts) {
    const RECT area = layout.content;
    const int gap = layout.gap;
    const int width = static_cast<int>(area.right - area.left);
    const int topHeight = max(292, static_cast<int>(area.bottom - area.top) * 55 / 100);
    const int leftWidth = width * 58 / 100;
    RECT simulation{area.left, area.top, area.left + leftWidth, area.top + topHeight};
    RECT evidence{simulation.right + gap, area.top, area.right, area.top + topHeight};

    Panel(hdc, simulation, kSurface, kAmber, 7);
    {
        ClipGuard clip(hdc, simulation);
        DrawTitle(hdc, simulation, "Impact simulation", "Estimated outcome - not measured proof", fonts);
        const int half = (simulation.right - simulation.left - 42) / 2;
        RECT before{simulation.left + 14, simulation.top + 54, simulation.left + 14 + half, simulation.top + 166};
        RECT after{before.right + 12, before.top, simulation.right - 14, before.bottom};
        Panel(hdc, before, kSurfaceSoft, kBorderStrong, 6);
        Panel(hdc, after, kSurfaceSoft, kCyan, 6);
        Text(hdc, RECT{before.left + 12, before.top + 8, before.right - 8, before.top + 28}, "CURRENT - MEASURED", kMuted, fonts.body);
        InfoRow(hdc, before, before.top + 34, "CPU", Percent(state.benchmark.beforeCpu), fonts);
        InfoRow(hdc, before, before.top + 58, "Memory", Percent(state.benchmark.beforeMemory), fonts);
        InfoRow(hdc, before, before.top + 82, "Risk", Percent(state.benchmark.beforeRisk), fonts);
        Text(hdc, RECT{after.left + 12, after.top + 8, after.right - 8, after.top + 28}, "AFTER - ESTIMATED", kCyan, fonts.body);
        InfoRow(hdc, after, after.top + 34, "CPU", Percent(state.benchmark.afterCpuEstimate), fonts);
        InfoRow(hdc, after, after.top + 58, "Memory", Percent(state.benchmark.afterMemoryEstimate), fonts);
        InfoRow(hdc, after, after.top + 82, "Risk", Percent(state.benchmark.afterRiskEstimate), fonts);
        const int rowsTop = before.bottom + 6;
        InfoRow(hdc, simulation, rowsTop, "RAM recovery", Memory(state.benchmark.recoveredRamMB), fonts, kCyan);
        InfoRow(hdc, simulation, rowsTop + 22, "CPU drop", Number(state.benchmark.cpuDropPercent, 1) + "%", fonts);
        InfoRow(hdc, simulation, rowsTop + 44, "Actions proposed", to_string(state.benchmark.actionsRecommended), fonts);
        InfoRow(hdc, simulation, rowsTop + 66, "User apps touched", to_string(state.benchmark.userAppsTouched), fonts,
                state.benchmark.userAppsTouched == 0 ? kTeal : kAmber);
        Text(hdc, RECT{simulation.left + 14, simulation.bottom - 30, simulation.right - 14, simulation.bottom - 8},
             "These values must not be used as a performance claim.", kAmber, fonts.section);
    }

    Panel(hdc, evidence, kSurface, kBorder, 7);
    {
        ClipGuard clip(hdc, evidence);
        DrawTitle(hdc, evidence, "Research evidence", "Claim gates protect against misleading results", fonts);
        Text(hdc, RECT{evidence.left + 14, evidence.top + 56, evidence.right - 14, evidence.top + 96},
             "NO CLAIM", kMuted, fonts.value);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Current source", "Simulation only", kAmber},
            {"Real repetitions", "Pending", kText},
            {"Randomized pairs", "Pending", kText},
            {"95% confidence", "Pending", kText},
            {"Safety failures", "Must equal zero", kText},
            {"Independent test", "Pending", kText},
        };
        int y = evidence.top + 104;
        for (const auto& row : rows) {
            InfoRow(hdc, evidence, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 22;
        }
        Text(hdc, RECT{evidence.left + 14, max(y + 6, static_cast<int>(evidence.bottom) - 54), evidence.right - 14, evidence.bottom - 12},
             "A qualified claim appears only after measured campaigns pass every predefined quality and safety gate.",
             kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    const int lowerTop = simulation.bottom + gap;
    const int lowerWidth = (width - gap * 2) / 3;
    const string titles[] = {"Benchmark laboratory", "Policy promotion", "Negative results"};
    const string states[] = {"READY FOR REAL RUNS", "SHADOW ONLY", "RETAINED"};
    const string descriptions[] = {
        "Randomized cold/warm plans, raw JSONL validation, median/p95/p99, bootstrap confidence intervals.",
        "Offline lower-confidence benefit must beat the no-intervention baseline before promotion.",
        "Unsafe, neutral, and failed experiments stay visible and are never removed from reports.",
    };
    for (int index = 0; index < 3; ++index) {
        RECT card{area.left + index * (lowerWidth + gap), lowerTop,
                  area.left + index * (lowerWidth + gap) + lowerWidth, area.bottom};
        Panel(hdc, card, kSurface, index == 0 ? kCyan : kBorder, 7);
        ClipGuard clip(hdc, card);
        DrawTitle(hdc, card, titles[index], states[index], fonts);
        Text(hdc, RECT{card.left + 14, card.top + 64, card.right - 14, card.bottom - 12}, descriptions[index],
             kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }
}

void DrawSettings(HDC hdc, const Layout& layout, const DashboardUiState& state, const DashboardUiFonts& fonts) {
    const RECT area = layout.content;
    const int gap = layout.gap;
    const int width = static_cast<int>(area.right - area.left);
    const int col = (width - gap * 2) / 3;
    RECT runtime{area.left, area.top, area.left + col, area.bottom};
    RECT config{runtime.right + gap, area.top, runtime.right + gap + col, area.bottom};
    RECT integrations{config.right + gap, area.top, area.right, area.bottom};

    Panel(hdc, runtime, kSurface, state.runtime.status == "HEALTHY" ? kTeal : kAmber, 7);
    {
        ClipGuard clip(hdc, runtime);
        DrawTitle(hdc, runtime, "Runtime and storage", state.runtime.summary, fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Health", state.runtime.status, state.runtime.status == "HEALTHY" ? kTeal : kAmber},
            {"Mode", state.performanceMode, kText},
            {"Model interval", to_string(state.predictIntervalSeconds) + " sec", kText},
            {"Cache", to_string(state.cacheSeconds) + " sec", kText},
            {"Model success", Percent(state.runtime.modelSuccessRate), kText},
            {"Fallback", Percent(state.runtime.fallbackRate), state.runtime.fallbackRate > 20.0 ? kAmber : kTeal},
            {"Prediction latency", Number(state.runtime.avgPredictionLatencyMs, 0) + " ms", kText},
            {"SQLite", state.storageReady ? "HEALTHY" : "OFFLINE", state.storageReady ? kTeal : kRed},
            {"Write queue", to_string(state.pendingWrites), kText},
            {"Storage success", Percent(state.runtime.storageSuccessRate), kText},
            {"Agent", state.agent.status, kText},
            {"Tray icon", state.agent.trayIconReady ? "READY" : "NOT READY", kText},
        };
        int y = runtime.top + 64;
        for (const auto& row : rows) {
            InfoRow(hdc, runtime, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Text(hdc, RECT{runtime.left + 14, runtime.bottom - 64, runtime.right - 14, runtime.bottom - 12},
             "Last failure: " + state.runtime.lastFailure, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    Panel(hdc, config, kSurface, kBorder, 7);
    {
        ClipGuard clip(hdc, config);
        DrawTitle(hdc, config, "Monitoring configuration", "Read from config.txt at startup", fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"CPU threshold", to_string(state.cpuThreshold) + "%", kText},
            {"Memory threshold", to_string(state.memoryThreshold) + "%", kText},
            {"Disk free threshold", to_string(state.diskThreshold) + "%", kText},
            {"Warning risk", to_string(state.warningThreshold) + "%", kText},
            {"Critical risk", to_string(state.criticalThreshold) + "%", kText},
            {"Scenario label", Upper(state.system.scenarioLabel), kText},
        };
        int y = config.top + 64;
        for (const auto& row : rows) {
            InfoRow(hdc, config, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Rule(hdc, config.left + 14, y + 12, config.right - 14, y + 12);
        Text(hdc, RECT{config.left + 14, y + 22, config.right - 14, y + 44}, "ACTION CONTROLS", kFaint, fonts.body);
        const tuple<const char*, string, COLORREF> controlRows[] = {
            {"Execution", state.actionExecutionEnabled ? "ENABLED" : "DISABLED", state.actionExecutionEnabled ? kAmber : kTeal},
            {"Global lock", state.actionGlobalDisable ? "ON" : "OFF", state.actionGlobalDisable ? kTeal : kAmber},
            {"Online policy", state.onlinePolicyEnabled ? "ENABLED" : "DISABLED", kText},
            {"Promoted", state.onlinePolicyPromoted ? "YES" : "NO", kText},
        };
        y += 50;
        for (const auto& row : controlRows) {
            InfoRow(hdc, config, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Text(hdc, RECT{config.left + 14, config.bottom - 70, config.right - 14, config.bottom - 12},
             "Restart after editing config.txt. Safety settings cannot be changed from this dashboard.",
             kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }

    Panel(hdc, integrations, kSurface, kBorder, 7);
    {
        ClipGuard clip(hdc, integrations);
        DrawTitle(hdc, integrations, "Cooperative integrations", "Opt-in and capability detected", fonts);
        const tuple<const char*, string, COLORREF> rows[] = {
            {"Browser bridge", state.browserIntegrationEnabled ? "ENABLED" : "OFF", state.browserIntegrationEnabled ? kCyan : kMuted},
            {"BITS adapter", state.bitsIntegrationEnabled ? "ENABLED" : "OFF", state.bitsIntegrationEnabled ? kCyan : kMuted},
            {"Prefetch", state.prefetchEnabled ? "ENABLED" : "OFF", state.prefetchEnabled ? kCyan : kMuted},
        };
        int y = integrations.top + 64;
        for (const auto& row : rows) {
            InfoRow(hdc, integrations, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Rule(hdc, integrations.left + 14, y + 12, integrations.right - 14, y + 12);
        Text(hdc, RECT{integrations.left + 14, y + 22, integrations.right - 14, y + 44}, "BACKGROUND AGENT", kFaint, fonts.body);
        const tuple<const char*, string, COLORREF> agentRows[] = {
            {"Status", state.agent.status, kText},
            {"Silent monitor", state.agent.silentMonitoring ? "ACTIVE" : "OFF", kText},
            {"Start on boot", state.agent.startOnBootConfigured ? "CONFIGURED" : "OPTIONAL", kText},
            {"Dashboard", state.agent.dashboardVisible ? "VISIBLE" : "HIDDEN", kText},
            {"Quick Restore", state.agent.quickRestoreAvailable ? "AVAILABLE" : "IDLE", kText},
        };
        y += 50;
        for (const auto& row : agentRows) {
            InfoRow(hdc, integrations, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Rule(hdc, integrations.left + 14, y + 12, integrations.right - 14, y + 12);
        Text(hdc, RECT{integrations.left + 14, y + 22, integrations.right - 14, y + 44}, "MODEL CONTRACT", kFaint, fonts.body);
        const tuple<const char*, string, COLORREF> modelRows[] = {
            {"Readiness", DisplayToken(state.modelReadiness), kText},
            {"Feature count", to_string(state.modelFeatureCount), kText},
        };
        y += 50;
        for (const auto& row : modelRows) {
            InfoRow(hdc, integrations, y, get<0>(row), get<1>(row), fonts, get<2>(row));
            y += 24;
        }
        Text(hdc, RECT{integrations.left + 14, max(y + 6, static_cast<int>(integrations.bottom) - 58), integrations.right - 14, integrations.bottom - 12},
             "Model built: " + state.modelGeneratedAt, kMuted, fonts.body, DT_LEFT | DT_WORDBREAK | DT_END_ELLIPSIS);
    }
}

} // namespace

void DrawModernDashboard(HDC hdc, const RECT& client, const DashboardUiState& state, DashboardView view, const DashboardUiFonts& fonts,
                         const POINT* mouse) {
    const Layout layout = BuildLayout(client);
    DrawChrome(hdc, client, layout, state, view, fonts, mouse);
    switch (view) {
    case DashboardView::Overview:
        DrawOverview(hdc, layout, state, fonts);
        break;
    case DashboardView::Processes:
        DrawProcesses(hdc, layout, state, fonts);
        break;
    case DashboardView::Intelligence:
        DrawIntelligence(hdc, layout, state, fonts);
        break;
    case DashboardView::Safety:
        DrawSafety(hdc, layout, state, fonts);
        break;
    case DashboardView::Experiments:
        DrawExperiments(hdc, layout, state, fonts);
        break;
    case DashboardView::Settings:
        DrawSettings(hdc, layout, state, fonts);
        break;
    }
    DrawFooter(hdc, client, layout, state, fonts);
}

DashboardView HitTestDashboardNavigation(const RECT& client, int x, int y, DashboardView current) {
    const Layout layout = BuildLayout(client);
    const DashboardView views[] = {
        DashboardView::Overview,
        DashboardView::Processes,
        DashboardView::Intelligence,
        DashboardView::Safety,
        DashboardView::Experiments,
        DashboardView::Settings,
    };
    for (int index = 0; index < 6; ++index) {
        const RECT bounds = NavRect(layout, index);
        if (x >= bounds.left && x <= bounds.right && y >= bounds.top && y <= bounds.bottom) return views[index];
    }
    return current;
}

bool HitTestDashboardClickable(const RECT& client, int x, int y, DashboardView current) {
    const Layout layout = BuildLayout(client);
    for (int index = 0; index < 6; ++index) {
        const RECT bounds = NavRect(layout, index);
        if (PtInRect(&bounds, POINT{x, y})) return true;
    }
    return HitTestDashboardManualCanary(client, x, y, current);
}



bool HitTestDashboardManualCanary(const RECT& client, int x, int y, DashboardView current) {
    if (current != DashboardView::Overview) return false;
    const Layout layout = BuildLayout(client);
    const RECT area = layout.content;
    const int width = static_cast<int>(area.right - area.left);
    const int bodyTop = OverviewBodyTop(area, layout.gap);
    const int rightWidth = max(300, min(365, width / 3));
    const int leftRight = area.right - rightWidth - layout.gap;
    const RECT opportunity{leftRight + layout.gap, bodyTop, area.right, area.bottom};
    const int footerTop = opportunity.bottom - OpportunityFooterHeight();
    const RECT button{opportunity.left + 12, footerTop - 4, opportunity.right - 12, opportunity.bottom - 8};
    return x >= button.left && x <= button.right && y >= button.top && y <= button.bottom;
}
