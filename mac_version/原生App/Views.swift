// 芥子听课 · 界面（SwiftUI）
//
// 三页：主页（截取关键帧、语音转文字）/ 下载回放 / 设置，右上角三个图标切换。
// 主页和下载页是同一套骨架：左栏选一项，右边一张卡片列出内容，底栏放“要做什么”和主按钮。

import SwiftUI
import WebKit

// MARK: 颜色和小部件

extension Color {
    static func dyn(_ light: UInt32, _ dark: UInt32) -> Color {
        Color(nsColor: NSColor(name: nil) { a in
            let v = a.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? dark : light
            return NSColor(srgbRed: CGFloat((v >> 16) & 255) / 255, green: CGFloat((v >> 8) & 255) / 255, blue: CGFloat(v & 255) / 255, alpha: 1)
        })
    }
    static let bg = dyn(0xf1f1f1, 0x191919), panel = dyn(0xffffff, 0x232323), panel2 = dyn(0xf3f3f3, 0x2a2a2a)
    // 列表只用灰阶区分状态。浅色普通行留出亮度，选中后可提到白色。
    static let rowBase = dyn(0xf7f7f7, 0x232323), rowHover = dyn(0xededed, 0x292929)
    static let rowSelected = dyn(0xffffff, 0x2f2f2f), rowSelectedHover = dyn(0xfbfbfb, 0x353535)
    static let line = dyn(0xdedede, 0x3e3e3e), line2 = dyn(0xe9e9e9, 0x303030)
    static let ink = dyn(0x242424, 0xf0f0f0), ink2 = dyn(0x535353, 0xc6c6c6), ink3 = dyn(0x676767, 0xaaaaaa)
    // 强调色跟着主题走（设置页里选），所以是算出来的，不是固定值
    static var accent: Color { dyn(Theme.current.light, Theme.current.dark) }
    // 色样和进度条使用标记色，勾选框使用主题主色。
    static var accentMark: Color { Theme.current.mark }
    static var accentInk: Color { dyn(0xffffff, Theme.current.inkDark) }
    static var accentSoft: Color { dyn(Theme.current.softLight, Theme.current.softDark) }
    static let bad = dyn(0xb3372b, 0xef8377), badSoft = dyn(0xfbe9e6, 0x3a1f1c), warn = dyn(0x8f5206, 0xe0a955)
}
let snap = Animation.snappy(duration: 0.22)

/// 主题颜色：每种都配好了浅色 / 深色外观下的主色和淡底色。网页查看窗口（themes.css）用的是同一张表
struct Theme: Identifiable, Equatable {
    var id: String; var name: String
    var light: UInt32; var dark: UInt32; var softLight: UInt32; var softDark: UInt32; var inkDark: UInt32; var markLight: UInt32
    var mark: Color { Color.dyn(markLight, dark) }
    static let all = [
        Theme(id: "green", name: "墨绿", light: 0x1f6b52, dark: 0x58b894, softLight: 0xe3f0ea, softDark: 0x1d3229, inkDark: 0x0f1a15, markLight: 0x1f6b52),
        Theme(id: "blue", name: "海蓝", light: 0x1468e3, dark: 0x70c2ff, softLight: 0xeaf4ff, softDark: 0x14375b, inkDark: 0x062541, markLight: 0x2587ff),
        Theme(id: "purple", name: "藤紫", light: 0x8143eb, dark: 0xc5a1ff, softLight: 0xf5efff, softDark: 0x3c275a, inkDark: 0x230c42, markLight: 0x9959ff),
        Theme(id: "rose", name: "豆沙", light: 0xd12565, dark: 0xff94b5, softLight: 0xfff0f4, softDark: 0x502439, inkDark: 0x420f26, markLight: 0xf84a85),
        Theme(id: "amber", name: "琥珀", light: 0xbe4b00, dark: 0xffc15a, softLight: 0xfff4de, softDark: 0x4d3214, inkDark: 0x331e03, markLight: 0xef6b00),
        Theme(id: "graphite", name: "石墨", light: 0x596f94, dark: 0xb7cffb, softLight: 0xf0f5ff, softDark: 0x2c3852, inkDark: 0x141e34, markLight: 0x728cb9),
    ]
    static var current = all.first { $0.id == UserDefaults.standard.string(forKey: "theme") } ?? all[0]
}

/// 方形勾选框：off / on / part（部分选中）/ dash（灰色的“−”，表示已经有了、不用选）
struct Check: View {
    enum Kind { case off, on, part, dash }
    var kind: Kind
    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 6, style: .continuous)
                .fill(kind == .on || kind == .part ? Color.accent : kind == .dash ? Color.line2 : Color.panel)
            RoundedRectangle(cornerRadius: 6, style: .continuous)
                .strokeBorder(kind == .off ? Color.ink3.opacity(0.55) : .clear, lineWidth: 1.25)
            if kind == .on { Image(systemName: "checkmark").font(.system(size: 10.5, weight: .heavy)).foregroundStyle(Color.accentInk).transition(.scale(scale: 0.5).combined(with: .opacity)) }
            if kind == .part || kind == .dash { Capsule().fill(kind == .dash ? Color.ink3.opacity(0.8) : Color.accentInk).frame(width: 9, height: 2.2) }
        }
        .frame(width: 19, height: 19).animation(snap, value: kind)
    }
}

struct Chip: View {
    enum Tone { case result, run, bad }
    var text: String; var icon: String? = nil; var tone: Tone = .result; var spinning = false; var link = false
    @State private var hover = false
    @Environment(\.isEnabled) private var enabled
    var body: some View {
        let lit = link && hover && enabled
        let chipBackground = tone == .bad ? Color.badSoft : tone == .run || lit ? Color.accentSoft : Color.ink.opacity(0.055)
        HStack(spacing: 5) {
            if spinning { ProgressView().controlSize(.mini).scaleEffect(0.85) }
            else if let i = icon { Image(systemName: i).font(.system(size: 10.5, weight: .medium)).foregroundStyle(tone == .bad ? Color.bad : lit ? Color.accent : Color.ink3) }
            Text(text).lineLimit(1)
        }
        .font(.system(size: 12, weight: .medium)).monospacedDigit()
        .foregroundStyle(tone == .bad ? Color.bad : tone == .run || lit ? Color.accent : Color.ink2)
        .padding(.horizontal, 9).frame(height: Layout.statusHeight)
        .background(RoundedRectangle(cornerRadius: 7, style: .continuous).fill(chipBackground))
        .overlay(RoundedRectangle(cornerRadius: 7, style: .continuous)
            .strokeBorder((tone == .bad ? Color.bad : Color.accent).opacity(lit ? 0.45 : 0), lineWidth: 1).allowsHitTesting(false))
        .background { if lit { HandCursor().allowsHitTesting(false) } }
        .onHover { hover = $0 }.animation(.easeOut(duration: 0.12), value: hover)
    }
}

private enum Layout {
    static let heading = Font.system(size: 15, weight: .semibold)
    static let barControl: CGFloat = 40
    static let statusHeight: CGFloat = 23
}

// 光标区域由窗口管理。移出、滚动、切页或禁用时随视图撤销，不全局切换鼠标指针。
private struct HandCursor: NSViewRepresentable {
    final class Area: NSView {
        override func hitTest(_ point: NSPoint) -> NSView? { nil }
        override func resetCursorRects() {
            super.resetCursorRects()
            addCursorRect(visibleRect, cursor: .pointingHand)
        }
    }
    func makeNSView(context: Context) -> Area { Area() }
    func updateNSView(_ view: Area, context: Context) {}
}

private enum HoverStyle {
    case surface(CGFloat), selected(CGFloat), primary, check, swatch(Color), row(selected: Bool)
}

private struct ControlHover: ViewModifier {
    let style: HoverStyle
    let active: Bool
    @Environment(\.isEnabled) private var enabled
    @State private var inside = false

    @ViewBuilder private var highlight: some View {
        switch style {
        case .surface(let radius):
            RoundedRectangle(cornerRadius: radius, style: .continuous).fill(Color.ink.opacity(0.09))
        case .selected(let radius):
            RoundedRectangle(cornerRadius: radius, style: .continuous).strokeBorder(Color.accent.opacity(0.42), lineWidth: 1)
        case .check:
            RoundedRectangle(cornerRadius: 8, style: .continuous).strokeBorder(Color.accent.opacity(0.60), lineWidth: 1.5)
                .frame(width: 25, height: 25).offset(x: -3)
        case .swatch(let color):
            Circle().strokeBorder(color.opacity(0.65), lineWidth: 1.5).frame(width: 29, height: 29)
        case .primary, .row:
            Color.clear
        }
    }

    func body(content: Content) -> some View {
        let hot = inside && enabled && active
        content
            .background {
                // 主按钮和列表行只改变底色，文字、图片和行内按钮保持原样。
                if case .primary = style {
                    RoundedRectangle(cornerRadius: 10, style: .continuous).fill(Color.ink.opacity(hot ? 0.16 : 0))
                }
                if case .row(let selected) = style {
                    selected ? (hot ? Color.rowSelectedHover : Color.rowSelected)
                             : (hot ? Color.rowHover : Color.rowBase)
                }
                if hot { HandCursor().allowsHitTesting(false) }
            }
            .overlay(alignment: alignment) { highlight.opacity(hot ? 1 : 0).allowsHitTesting(false) }
            .animation(.easeOut(duration: 0.10), value: hot)
            .onHover { inside = $0 }
    }

    private var alignment: Alignment {
        if case .check = style { return .leading }
        return .center
    }
}

private extension View {
    func controlHover(_ style: HoverStyle = .surface(8), active: Bool = true) -> some View {
        modifier(ControlHover(style: style, active: active))
    }
}

/// 普通、主操作、无底色和危险操作按钮。
struct Pill: ButtonStyle {
    enum Kind { case normal, primary, ghost, danger }
    var kind: Kind = .normal; var height: CGFloat = 36
    @Environment(\.isEnabled) var enabled
    func makeBody(configuration c: Configuration) -> some View {
        c.label.font(.system(size: 14, weight: kind == .primary ? .semibold : .medium)).lineLimit(1)
            .foregroundStyle(kind == .primary ? Color.accentInk : kind == .danger ? Color.bad : Color.ink)
            .padding(.horizontal, kind == .primary ? 20 : 14).frame(height: height)
            .contentShape(Rectangle()).controlHover(kind == .primary ? .primary : .surface(10))
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(kind == .primary ? Color.accent : kind == .ghost ? Color.clear : Color.line2))
            .opacity(enabled ? (c.isPressed ? 0.8 : 1) : 0.42).scaleEffect(c.isPressed ? 0.97 : 1)
            .animation(.easeOut(duration: 0.1), value: c.isPressed)
    }
}

/// 贴在页面上的卡片：细边线加很淡的一层阴影
struct Card<Content: View>: View {
    @ViewBuilder var content: Content
    var body: some View {
        VStack(spacing: 0) { content }
            .background(Color.panel)
            .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(Color.line.opacity(0.9), lineWidth: 1))
            .shadow(color: .black.opacity(0.04), radius: 2, y: 1)
    }
}

/// 左栏里的一项（文件夹、课程或设置）
struct SideItem<Trailing: View>: View {
    var title: String; var subtitle: String; var selected: Bool; var wrap = false
    var titleDetail: String? = nil
    @ViewBuilder var trailing: Trailing
    var action: () -> Void
    var body: some View {
        Button(action: action) {
            VStack(alignment: .leading, spacing: 3) {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Text(title).font(.system(size: 14, weight: .semibold)).foregroundStyle(selected ? Color.ink : Color.ink.opacity(0.88)).lineLimit(wrap ? 3 : 1).multilineTextAlignment(.leading)
                    if let titleDetail {
                        Spacer(minLength: 0)
                        Text(titleDetail).font(.system(size: 11.5)).foregroundStyle(Color.ink3).monospacedDigit().lineLimit(1)
                    }
                }
                HStack(spacing: 6) {
                    if !subtitle.isEmpty { Text(subtitle).font(.system(size: 11.5)).foregroundStyle(Color.ink3).lineLimit(1).monospacedDigit() }
                    Spacer(minLength: 0); trailing
                }
            }
            .padding(.horizontal, 12).padding(.vertical, 9).frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(selected ? Color.panel : .clear))
            .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).strokeBorder(selected ? Color.line : .clear, lineWidth: 1))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain).controlHover(selected ? .selected(10) : .surface(10)).animation(snap, value: selected)
    }
}

// MARK: 整体

struct RootView: View {
    @ObservedObject var store: Store
    var body: some View {
        VStack(spacing: 0) {
            ZStack {
                switch store.page {
                case .home: HomePage(store: store).transition(.opacity)
                case .download: DownloadPage(store: store).transition(.opacity)
                case .settings: SettingsPage(store: store).transition(.opacity)
                }
                if let w = store.web {                            // 看板书 / 时间轴 / 转写稿 / 框选位置：就在这个窗口里打开，网页里点“返回”回来
                    WebPane(url: w.url) { store.web = nil }.id(w.url).background(Color.bg).transition(.opacity)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .id(store.theme)                                   // 强调色不是界面状态的一部分，换主题时整页重画一遍才会全部跟上
        .background(Color.bg).foregroundStyle(Color.ink)
        .overlay(alignment: .bottom) {
            if let t = store.toast {
                Text(t).font(.system(size: 14)).foregroundStyle(Color.bg).padding(.horizontal, 16).padding(.vertical, 10)
                    .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(Color.ink)).padding(.bottom, 84)
                    .transition(.move(edge: .bottom).combined(with: .opacity))
            }
        }
        .animation(snap, value: store.toast).animation(.easeOut(duration: 0.16), value: store.page).animation(.easeOut(duration: 0.18), value: store.web)
        .sheet(isPresented: Binding(get: { store.boardPlan != nil }, set: { if !$0 { store.boardPlan = nil } })) {
            if let p = store.boardPlan { CaptureSheet(store: store, plan: p) }
        }
        .sheet(isPresented: Binding(get: { store.transPlan != nil }, set: { if !$0 { store.transPlan = nil } })) {
            if let p = store.transPlan { TransSheet(store: store, plan: p) }
        }
        .sheet(isPresented: Binding(get: { store.promptFolder != nil }, set: { if !$0 { store.promptFolder = nil } })) {
            if let f = store.promptFolder { PromptSheet(store: store, folder: f) }
        }
    }
}

/// 标题栏左边的名字
struct TitleLabel: View {
    var body: some View { Text("芥子听课").font(.system(size: 17, weight: .semibold)).foregroundStyle(Color.ink).padding(.leading, 10).fixedSize() }
}
/// 标题栏右边：组件提示，和切换三页的图标
struct TopIcons: View {
    @ObservedObject var store: Store
    var body: some View {
        HStack(spacing: 4) {
            if let s = store.state, s.components_ready == false {
                Button { store.page = .settings; store.settingsTab = 0 } label: {
                    HStack(spacing: 6) { Circle().fill(Color.warn).frame(width: 7, height: 7); Text("部分功能组件尚未安装").font(.system(size: 13)).foregroundStyle(Color.ink2).lineLimit(1).fixedSize() }
                        .padding(.horizontal, 10).frame(height: 30).contentShape(Rectangle())
                }.buttonStyle(.plain).controlHover().help("前往“设置 → 依赖组件”")
            }
            tab(.home, "house", "主页：截取关键帧、语音转文字")
            tab(.download, "arrow.down.to.line", store.haoxue ? "从好学下载回放" : "从教学网下载回放")
                .overlay(alignment: .topTrailing) {
                    let n = store.jobs.filter { $0.kind == "dl" && $0.live }.count
                    if n > 0 { Text("\(n)").font(.system(size: 10, weight: .bold)).foregroundStyle(Color.accentInk).padding(.horizontal, 4.5).frame(minWidth: 15, minHeight: 15)
                        .background(Capsule().fill(Color.accent)).offset(x: 3, y: -3) }
                }
            tab(.settings, "gearshape", "设置")
        }
        .padding(.trailing, 14).frame(width: 340, height: 36, alignment: .trailing)        // 宽度固定：标题栏部件的大小只在装上去时量一次，为组件提示预留空间
        .animation(.easeOut(duration: 0.16), value: store.page).id(store.theme)
    }
    func tab(_ p: Page, _ icon: String, _ tip: String) -> some View {
        let on = store.page == p
        return Button { store.page = p; store.web = nil; if p == .download, !store.byDate, case .idle = store.courses { Task { await store.loadCourses() } } } label: {
            Image(systemName: on ? icon + (icon == "arrow.down.to.line" ? "" : ".fill") : icon).font(.system(size: 14, weight: .medium)).foregroundStyle(on ? Color.accent : Color.ink3)
                .frame(width: 36, height: 30)
                .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(on ? Color.accentSoft : .clear))
                .contentShape(Rectangle())
        }.buttonStyle(.plain).controlHover(on ? .selected(8) : .surface(8)).help(tip).accessibilityLabel(tip)        // 不加的话，旁白读出的是图标的英文名
    }
}

/// 底栏：左边放说明或选项，右边是主按钮
struct BottomBar<Content: View>: View {
    @ViewBuilder var content: Content
    var body: some View {
        HStack(spacing: 10) { content }
            .padding(.horizontal, 20).frame(height: 64)
            .background(Color.panel).overlay(alignment: .top) { Rectangle().fill(Color.line).frame(height: 1) }
    }
}

/// 页面或一栏正中间的一句话：正在读取（带转圈）或一句说明
struct Waiting: View {
    var text: String; var hint = ""; var spinning = true
    var body: some View {
        VStack(spacing: 10) {
            if spinning { ProgressView().controlSize(.small).padding(.bottom, 2) }
            Text(text).font(.system(size: 14)).foregroundStyle(Color.ink2)
            if !hint.isEmpty { Text(hint).font(.system(size: 13)).foregroundStyle(Color.ink3) }
        }
        .multilineTextAlignment(.center).frame(maxWidth: .infinity, maxHeight: .infinity).padding(.bottom, 40)
    }
}

// MARK: 主页

struct HomePage: View {
    @ObservedObject var store: Store
    var body: some View {
        if store.state == nil { Waiting(text: "正在读取…") }
        else if store.folders.isEmpty { EmptyHome(store: store) }
        else {
            VStack(spacing: 0) {
                HStack(alignment: .top, spacing: 16) {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 4) {
                            ForEach(store.folders, id: \.self) { f in folderItem(f) }
                            Button { store.addFolder() } label: {
                                Label("添加文件夹", systemImage: "plus").labelStyle(.titleAndIcon).font(.system(size: 14, weight: .medium)).foregroundStyle(Color.ink2)
                                    .frame(maxWidth: .infinity).frame(height: 36)
                                    .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(Color.line2.opacity(0.7)))
                                    .contentShape(Rectangle())
                            }.buttonStyle(.plain).controlHover(.surface(10)).padding(.top, 8)
                        }.padding(.top, 8).padding(.bottom, 4).padding(.leading, 20).padding(.trailing, 2)
                    }.frame(width: 256)
                    VideoCard(store: store).padding(.top, 8).padding(.trailing, 20).padding(.bottom, 16)
                }
                HomeBar(store: store)
            }
        }
    }
    func folderItem(_ f: String) -> some View {
        let vs = store.videos(in: f), sel = vs.filter { store.selection.contains($0.id) }.count
        let running = vs.contains { v in store.jobs(of: v.id).contains(where: \.live) }
        return SideItem(title: store.name(of: f), subtitle: "\(vs.count) 个 · 截取 \(vs.filter(\.board.done).count) · 转录 \(vs.filter(\.trans.done).count)", selected: f == store.current) {
            if running { ProgressView().controlSize(.mini) }
            if vs.contains(where: store.failed) { Circle().fill(Color.bad).frame(width: 8, height: 8).help("有视频处理失败") }
            if sel > 0 { Text("已选 \(sel)").font(.system(size: 11.5, weight: .medium)).foregroundStyle(Color.accent).padding(.horizontal, 7).padding(.vertical, 1.5).background(Capsule().fill(Color.accentSoft)) }
        } action: { withAnimation(snap) { store.setCurrent(f) } }
        .help(f)
    }
}

struct EmptyHome: View {
    @ObservedObject var store: Store
    var body: some View {
        VStack(spacing: 14) {
            Image(systemName: "rectangle.on.rectangle.angled").font(.system(size: 30)).foregroundStyle(Color.accent)
                .frame(width: 72, height: 72).background(RoundedRectangle(cornerRadius: 20, style: .continuous).fill(Color.accentSoft))
            Text("添加课程录像文件夹").font(.system(size: 20, weight: .bold))
            Text("自动截取板书和幻灯片，并将语音转为文字。\n结果保存在视频所在的文件夹中，原视频不会被修改。").multilineTextAlignment(.center).foregroundStyle(Color.ink2)
            HStack(spacing: 10) {
                Button("选择文件夹…") { store.addFolder() }.buttonStyle(Pill(kind: .primary, height: 42))
                Button(store.haoxue ? "从好学下载回放…" : "从教学网下载回放…") { store.page = .download; Task { await store.loadCourses() } }.buttonStyle(Pill(height: 42))
            }.padding(.top, 6)
        }.frame(maxWidth: .infinity, maxHeight: .infinity).padding(.bottom, 60)
    }
}

struct VideoCard: View {
    @ObservedObject var store: Store
    var body: some View {
        let f = store.current ?? "", vs = store.videos(in: f)
        let sel = vs.filter { store.selection.contains($0.id) }.count
        let running = vs.filter { v in store.jobs(of: v.id).contains(where: \.live) }.count
        Card {
            HStack(spacing: 10) {
                Button { withAnimation(snap) { store.toggleAll() } } label: { Check(kind: sel == 0 ? .off : sel == vs.count ? .on : .part) }.buttonStyle(.plain).controlHover(.check).disabled(vs.isEmpty).help("全选 / 取消全选")
                Text(store.name(of: f)).font(Layout.heading).lineLimit(1)
                Text("\(vs.count) 个视频" + (vs.contains { $0.regions != nil } ? " · 已框选位置" : "")).font(.system(size: 13)).foregroundStyle(Color.ink3).monospacedDigit()
                Spacer()
                if running > 0 { Chip(text: "正在处理 \(running) 个", tone: .run, spinning: true) }
                Menu {
                    Button("框选黑板和幻灯片位置…") { store.openWeb(.picker(f), "框选位置 · " + store.name(of: f)) }
                    Button("转录提示词和热词…") { store.promptFolder = f }
                    Button("在访达中打开") { store.send("app/open", ["what": "folder", "folder": f]) }
                    Divider()
                    Button("移除此文件夹…", role: .destructive) { store.removeFolder(f) }
                } label: { Image(systemName: "ellipsis").font(.system(size: 14, weight: .semibold)).foregroundStyle(Color.ink3).frame(width: 30, height: 28).contentShape(Rectangle()) }
                .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize().controlHover().help("更多").accessibilityLabel("更多")
            }
            .padding(.leading, 16).padding(.trailing, 10).frame(height: 46).background(Color.panel2)
            Rectangle().fill(Color.line2).frame(height: 1)
            if vs.isEmpty { Text("此文件夹中没有视频。").foregroundStyle(Color.ink3).frame(maxWidth: .infinity, alignment: .leading).padding(16) }
            else {
                ScrollView {
                    LazyVStack(spacing: 0) {
                        ForEach(vs) { v in
                            VideoRow(store: store, video: v, showCourse: Set(vs.map(\.nice.course)).count > 1)
                            if v.id != vs.last?.id { Rectangle().fill(Color.line2).frame(height: 1) }
                        }
                    }
                }
                .background(Color.rowBase)
                .id(f)                                   // 换文件夹时回到顶部
            }
        }
        .transition(.opacity)
    }
}

private func videoDuration(_ seconds: Double) -> String {
    guard seconds > 0 else { return "" }
    if seconds < 60 { return "\(max(1, Int(seconds.rounded()))) 秒" }
    let total = Int((seconds / 60).rounded()), h = total / 60, m = total % 60
    return h > 0 ? (m > 0 ? "\(h) 小时 \(m) 分" : "\(h) 小时") : "\(m) 分钟"
}

struct VideoRow: View {
    @ObservedObject var store: Store
    var video: Video; var showCourse: Bool
    var body: some View {
        let v = video, on = store.selection.contains(v.id), n = v.nice
        let live = store.jobs(of: v.id).filter(\.live)
        HStack(spacing: 14) {
            Check(kind: on ? .on : .off)
            Thumb(store: store, id: v.id)
            VStack(alignment: .leading, spacing: 6) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(n.title).font(.system(size: 14, weight: .semibold)).lineLimit(1)
                    if showCourse && !n.course.isEmpty { Text(n.course).font(.system(size: 13)).foregroundStyle(Color.ink3).lineLimit(1) }
                }
                HStack(spacing: 6) {
                    boardChip(v); transChip(v)
                }.frame(height: Layout.statusHeight)
                if !live.isEmpty {
                    HStack(spacing: 3) { ForEach(live) { j in ProgressView(value: j.status == "queued" ? 0 : max(0.02, j.progress)).progressViewStyle(.linear).tint(Color.accentMark) } }.frame(height: 4).frame(maxWidth: 420)
                }
            }
            Spacer(minLength: 8)
            if !live.isEmpty { Button("取消") { live.forEach { store.send("app/cancel", ["job": $0.id]) } }.buttonStyle(Pill(kind: .danger, height: 28)) }
            else { Text(videoDuration(v.dur)).fixedSize().font(.system(size: 13)).foregroundStyle(Color.ink3).monospacedDigit().lineLimit(1) }
        }
        .padding(.leading, 16).padding(.trailing, 18).padding(.vertical, 9)
        .contentShape(Rectangle()).controlHover(.row(selected: on))
        .onTapGesture { withAnimation(snap) { store.toggle(v.id) } }
        .help(v.name)
    }
    @ViewBuilder func boardChip(_ v: Video) -> some View {
        if let j = store.lastJob(v.id, "board"), j.live {
            Chip(text: j.status == "queued" ? "截取 · 排队中" : "截取 · \(j.msg)" + (j.progress > 0.04 && j.progress < 0.98 ? " \(Int((j.progress * 100).rounded()))%" : ""), tone: .run, spinning: j.status != "queued")
        } else if let j = store.lastJob(v.id, "board"), j.status == "failed" {
            Button { store.send("app/open", ["id": v.id, "what": "log", "kind": "board"]) } label: { Chip(text: "截取失败 · 查看日志", icon: "exclamationmark.triangle", tone: .bad, link: true) }.buttonStyle(.plain).help(j.msg)
        } else if v.board.done {
            Button { store.openWeb(.board(v.id), v.nice.title) } label: { Chip(text: "图片 \(v.board.boards + v.board.slides) 张", icon: "scribble.variable", link: true) }.buttonStyle(.plain)
                .help("板书 \(v.board.boards) 张，幻灯片 \(v.board.slides) 张。点击查看")
        } else { Text("未截取").font(.system(size: 12)).foregroundStyle(Color.ink3).padding(.trailing, 4) }
    }
    @ViewBuilder func transChip(_ v: Video) -> some View {
        if let j = store.lastJob(v.id, "trans"), j.live {
            Chip(text: j.status == "queued" ? "转录 · 排队中" : "转录 · \(j.msg)", tone: .run, spinning: j.status != "queued")
        } else if let j = store.lastJob(v.id, "trans"), j.status == "failed" {
            Button { store.send("app/open", ["id": v.id, "what": "log", "kind": "trans"]) } label: { Chip(text: "转录失败 · 查看日志", icon: "exclamationmark.triangle", tone: .bad, link: true) }.buttonStyle(.plain).help(j.msg)
        } else if v.trans.done {
            if v.trans.has { Button { store.openWeb(.transcript(v.id), "转写稿 · " + v.nice.title) } label: { Chip(text: "转写稿", icon: "text.alignleft", link: true) }.buttonStyle(.plain).help("点击查看转写稿") }
            else { Chip(text: "已转录", icon: "text.alignleft") }
        } else { Text("未转录").font(.system(size: 12)).foregroundStyle(Color.ink3) }
    }
}

/// 缩略图：每个视频只向后台要一次，之后记在内存里
struct Thumb: View {
    @ObservedObject var store: Store
    var id: String
    @State private var image: NSImage?
    static var cache = [String: NSImage]()
    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 6, style: .continuous).fill(Color.line2)
            if let i = image { Image(nsImage: i).resizable().scaledToFill().transition(.opacity) }
        }
        .frame(width: 108, height: 61).clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 6, style: .continuous).strokeBorder(Color.ink.opacity(0.08), lineWidth: 1))
        .task(id: id) {
            if let c = Thumb.cache[id] { image = c; return }
            guard let (data, _) = try? await URLSession.shared.data(from: store.api.url("app/thumb", ["id": id])), let i = NSImage(data: data) else { return }
            Thumb.cache[id] = i; withAnimation(.easeOut(duration: 0.2)) { image = i }
        }
    }
}

private let captureHeatLimit = 90
private let heatNote = "\(captureHeatLimit)°C 暂停"
private let fastNote = "可能漏截短暂画面"
private let presetNote = "适用于北大录播"
let heatTip = "最热三处的平均温度经平滑后，达到 82°C 时减速，90°C 时暂停，降至 78°C 后继续。单处达到 95°C 时立即暂停"
let presetTip = "教室小窗在右上角，电脑小窗在右下角。其他布局请关闭此项"
let fastTip = "仅分析视频关键帧，可能遗漏短暂显示的幻灯片，推拉黑板的跟踪也较粗略"

struct Toggle2: View {            // 底栏里的选项：点一下亮 / 灭
    var title: String; var note = ""; @Binding var on: Bool; var tip: String
    var plain = false                 // 设置页和确认窗口里的勾选框：勾上后不加浅色底、文字不变色，只有方框本身变化
    var trailingNote = false
    var body: some View {
        Button { withAnimation(snap) { on.toggle() } } label: {
            HStack(spacing: 8) {
                Check(kind: on ? .on : .off).scaleEffect(0.9)
                Text(title).font(.system(size: 14, weight: .medium)).foregroundStyle(plain ? Color.ink : on ? Color.accent : Color.ink2)
                if !note.isEmpty {
                    Text(note).font(.system(size: 13)).foregroundStyle(Color.ink3)
                        .frame(maxWidth: trailingNote ? .infinity : nil, alignment: .trailing)
                }
            }
            .padding(.leading, plain ? 0 : 10).padding(.trailing, plain ? 0 : 12)
            .frame(minHeight: plain ? 32 : Layout.barControl)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(on && !plain ? Color.accentSoft : .clear)).contentShape(Rectangle())
        }.buttonStyle(.plain).controlHover(plain ? .check : on ? .selected(10) : .surface(10)).help(tip)
    }
}

struct HomeBar: View {
    @ObservedObject var store: Store
    var body: some View {
        let jobs = store.jobs, run = jobs.filter(\.live)
        let n = store.selection.count, busy = run.contains { $0.kind != "dl" }
        let canRedo = store.optBoard && store.selection.contains { store.video($0)?.board.done == true }
        BottomBar {
            Toggle2(title: "截取关键帧", on: $store.optBoard, tip: "在擦除前截取完整板书；幻灯片每页保存一张")
            Toggle2(title: "语音转文字", on: $store.optTrans, tip: "将音频上传至阿里云百炼转为文字")
            if canRedo { Toggle2(title: "重截关键帧", on: $store.optRedo, tip: "重截所选视频的关键帧，原有结果改名保留").transition(.opacity) }
            Spacer()
            if !run.isEmpty {
                let all = jobs.filter { $0.batch == run.first?.batch }
                let p = all.reduce(0.0) { $0 + ($1.live ? $1.progress : 1) } / Double(max(1, all.count))
                Text("正在处理 \(run.filter { $0.status == "running" }.count) 个，排队 \(run.filter { $0.status == "queued" }.count) 个").font(.system(size: 14)).foregroundStyle(Color.ink2).monospacedDigit()
                ProgressView(value: p).progressViewStyle(.linear).tint(Color.accentMark).frame(minWidth: 60, idealWidth: 125, maxWidth: 150)
                Button("全部取消") { store.cancelAll() }.buttonStyle(Pill(kind: .danger, height: Layout.barControl))
            } else {
                let summary = store.state?.summary ?? ""
                Text(summary.isEmpty ? (n > 0 ? "" : "请先勾选视频") : summary).font(.system(size: 14)).foregroundStyle(Color.ink2).monospacedDigit()
            }
            Button((busy ? "加入队列" : "开始") + (n > 0 ? "（\(n) 个视频）" : "")) { Task { await store.startTapped() } }
                .buttonStyle(Pill(kind: .primary, height: Layout.barControl)).disabled(store.starting || n == 0 || (!store.optBoard && !store.optTrans)).monospacedDigit()
        }
        .animation(snap, value: canRedo)
        .onChange(of: canRedo) { _, ok in if !ok { store.optRedo = false } }
        .onChange(of: store.optBoard) { _, on in if !on { store.optRedo = false } }
    }
}

// MARK: 下载回放

struct DownloadPage: View {
    @ObservedObject var store: Store
    var body: some View {
        Group {
            if store.teachingLogin {
                ReplayLoginPage(api: store.api, source: store.haoxue ? .haoxue : .teaching,
                    completed: { store.replayLoginCompleted() }, canceled: { store.teachingLogin = false })
                    .id(store.haoxue)
            } else if let e = store.loggedOut {                 // 未登录或登录已失效：两种来源、两种查看方式都是这一页
                errorBox(e) { }
            } else if store.byDate { dateView } else {
            switch store.courses {
            case .idle, .loading: Waiting(text: "正在读取课程列表…", hint: "正在恢复" + store.replayName + "登录状态。")
            case .failed(let e): errorBox(e) { Task { await store.loadCourses(refresh: true) } }
            case .ready(let cs):
                if cs.isEmpty { emptyAccount } else {
                    VStack(spacing: 0) {
                        HStack(alignment: .top, spacing: 16) {
                            left.frame(width: 256)
                            VStack(spacing: 12) { DownloadJobs(store: store); right }
                                .padding(.top, 8).padding(.trailing, 20).padding(.bottom, 16).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
                        }
                        if case .ready(let ls) = store.lessons { bar(ls) }
                    }
                }
            }
            }
        }
        .overlay(alignment: .topLeading) {
            if showEmptyAccountMenu && !store.byDate && !store.teachingLogin {
                HStack { Spacer(); accountMenu }.frame(width: 236).padding(.leading, 20).padding(.top, 8)
            }
        }
        .task(id: store.byDate) {                                   // 进入本页或换了查看方式：读对应的内容
            if store.loggedOut != nil { return }                    // 未登录页上不反复读取（每读一次都会再弹出登录页）
            if store.byDate { if case .idle = store.dayLessons { await store.loadDay() } }
            else if case .idle = store.courses { await store.loadCourses() }
        }
    }
    var emptyAccount: some View {
        VStack(spacing: 14) {
            Waiting(text: "此账号下没有课程。", spinning: false).frame(maxHeight: 60)
        }.frame(maxWidth: .infinity, maxHeight: .infinity).padding(.bottom, 40)
    }

    private var showEmptyAccountMenu: Bool {
        switch store.courses {
        case .ready(let courses): return courses.isEmpty
        case .failed(let error): return error.kind != "login"
        default: return false
        }
    }
    var accountMenu: some View {
        Menu {
            Button("登录" + store.replayName) { store.beginReplayLogin() }
            Button("退出登录") { store.logoutTeaching() }.help("退出登录并停止下载；已下载的完整分段将保留")
            Button("刷新") { Task { if store.byDate { await store.loadDay(refresh: true) } else { await store.loadCourses(refresh: true) } } }
            if store.haoxue {                                   // 好学版可以换一种查看方式
                Divider()
                Picker("查看方式", selection: $store.replayByDate) { Text("按课程查看").tag(false); Text("按日期查看").tag(true) }.pickerStyle(.inline).labelsHidden()
            }
        } label: {
            Image(systemName: "ellipsis").font(.system(size: 12, weight: .semibold)).foregroundStyle(Color.ink2).frame(width: 32, height: 32)
                .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(Color.line2)).contentShape(Rectangle())
        }.menuStyle(.button).buttonStyle(.plain).menuIndicator(.hidden).controlHover().help(store.haoxue ? "刷新、查看方式" : "教学网菜单").accessibilityLabel(store.haoxue ? "刷新、查看方式" : "教学网菜单")
    }

    // MARK: 按日期查看（好学版）：左边年月和日历，右边是选中那一天的课次
    var dateView: some View {
        VStack(spacing: 0) {
            HStack(alignment: .top, spacing: 16) {
                VStack(alignment: .leading, spacing: 10) {
                    HStack(spacing: 6) {
                        dayMenu(DayCalendar.yearOptions(including: store.dayMonth).map { ("\($0) 年", String(format: "%04d", $0) + store.dayMonth.suffix(3)) }, title: store.dayMonth.prefix(4) + " 年", width: nil)
                        dayMenu((1...12).map { ("\($0) 月", store.dayMonth.prefix(5) + String(format: "%02d", $0)) }, title: "\(Int(store.dayMonth.suffix(2)) ?? 0) 月", width: 76)
                        accountMenu
                    }
                    DayCalendar(month: store.dayMonth, selected: store.dayDate) { store.selectDay($0) }
                    Spacer(minLength: 0)
                }
                .padding(.top, 8).padding(.leading, 20).frame(width: 256)
                VStack(spacing: 12) { DownloadJobs(store: store); dayRight }
                    .padding(.top, 8).padding(.trailing, 20).padding(.bottom, 16).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
            }
            if case .ready(let ls) = store.dayLessons { dayBar(ls) }
        }
    }
    /// 年、月各一个下拉；样式和学期下拉一致
    func dayMenu(_ options: [(name: String, month: String)], title: String, width: CGFloat?) -> some View {
        Menu {
            Picker("", selection: $store.dayMonth) { ForEach(options, id: \.month) { Text($0.name).tag($0.month) } }.pickerStyle(.inline).labelsHidden()
        } label: {
            HStack(spacing: 4) { Text(title).font(.system(size: 14, weight: .medium)).monospacedDigit().lineLimit(1); Spacer(minLength: 2); Image(systemName: "chevron.up.chevron.down").font(.system(size: 9.5, weight: .semibold)).foregroundStyle(Color.ink3) }
                .padding(.horizontal, 10).frame(height: 32).frame(maxWidth: width ?? .infinity)
                .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(Color.line2)).contentShape(Rectangle())
        }.menuStyle(.button).buttonStyle(.plain).menuIndicator(.hidden).controlHover().frame(maxWidth: width ?? .infinity)
    }
    @ViewBuilder var dayRight: some View {
        switch store.dayLessons {
        case .idle, .loading: Card { Waiting(text: "正在读取 " + DayCalendar.dayName(store.dayDate) + " 的课次…") }
        case .failed(let e): Card { errorBox(e) { Task { await store.loadDay(refresh: true) } } }
        case .ready(let ls): dayCard(ls).transition(.opacity)
        }
    }
    func dayCard(_ ls: [DayLesson]) -> some View {
        let ok = ls.filter(\.canPick), all = !ok.isEmpty && ok.allSatisfy { store.dayPicked.contains($0.i) }
        return Card {
            HStack(spacing: 10) {
                if ok.isEmpty { Check(kind: .dash).help("没有可下载的新课次") }
                else { Button { withAnimation(snap) { store.dayPicked = all ? [] : Set(ok.map(\.i)) } } label: { Check(kind: all ? .on : store.dayPicked.isEmpty ? .off : .part) }.buttonStyle(.plain).controlHover(.check).help("全选 / 取消全选可下载的课次") }
                Text(DayCalendar.dayName(store.dayDate)).font(Layout.heading).monospacedDigit().lineLimit(1)
                Text(ls.isEmpty ? "" : "\(ls.count) 节 · " + (ok.isEmpty ? "没有可下载的新课次" : "\(ok.count) 节可下载")).font(.system(size: 13)).foregroundStyle(Color.ink3)
                Spacer()
            }.padding(.horizontal, 16).frame(height: 46).background(Color.panel2)
            Rectangle().fill(Color.line2).frame(height: 1)
            if ls.isEmpty { Waiting(text: "这一天没有课次。", spinning: false) }
            else { ScrollView { LazyVStack(spacing: 0) { ForEach(ls) { l in
                DayLessonRow(lesson: l, on: store.dayPicked.contains(l.i)) { withAnimation(snap) { if store.dayPicked.contains(l.i) { store.dayPicked.remove(l.i) } else { store.dayPicked.insert(l.i) } } }
                    cancel: { if let j = l.job { store.send("app/cancel", ["job": j]) } }
                if l.id != ls.last?.id { Rectangle().fill(Color.line2).frame(height: 1) }
            } } }.background(Color.rowBase).id(store.dayDate) }
        }
    }
    func dayBar(_ ls: [DayLesson]) -> some View {
        let picked = ls.filter { store.dayPicked.contains($0.i) }, n = picked.count, any = ls.contains(where: \.canPick), busy = !store.downloadQueue.isEmpty
        let ask = picked.contains { $0.folder == nil }
        return BottomBar {
            Text(n == 0 ? "" : ask ? "开始时将询问保存位置，之后自动沿用" : "保存到各课程的回放文件夹").font(.system(size: 14)).foregroundStyle(Color.ink3).lineLimit(1)
                .help(picked.map { $0.course + "：" + ($0.folder.map { ($0 as NSString).abbreviatingWithTildeInPath } ?? "尚未选择") }.joined(separator: "\n"))
            Spacer()
            Text(!any ? "没有可下载的课次" : n == 0 ? (busy ? "下载进行中，可继续勾选课次加入队列" : "请先勾选课次") : "").font(.system(size: 14)).foregroundStyle(Color.ink3)
            Button((busy ? "加入队列" : "下载") + (n > 0 ? "（\(n) 节）" : "")) { Task { await store.startDay() } }.buttonStyle(Pill(kind: .primary, height: Layout.barControl)).disabled(n == 0).monospacedDigit()
        }
    }

    @ViewBuilder var left: some View {
        VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 6) {
                    if !store.termOptions.isEmpty {
                        Menu {
                            Picker("学期", selection: $store.term) { ForEach(store.termOptions, id: \.self) { Text(store.termName($0)).tag($0) } }.pickerStyle(.inline).labelsHidden()
                        } label: {
                            HStack { Text(store.termName(store.term)).font(.system(size: 14, weight: .medium)).lineLimit(1); Spacer(minLength: 4); Image(systemName: "chevron.up.chevron.down").font(.system(size: 9.5, weight: .semibold)).foregroundStyle(Color.ink3) }
                                .padding(.horizontal, 11).frame(height: 32).frame(maxWidth: .infinity)
                                .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(Color.line2)).contentShape(Rectangle())
                        }.menuStyle(.button).buttonStyle(.plain).menuIndicator(.hidden).controlHover()
                    } else { Spacer() }
                    accountMenu
                }
                ScrollView {
                    VStack(spacing: 4) {
                        ForEach(store.shownCourses) { c in
                            SideItem(title: c.name.isEmpty ? c.label : c.name, subtitle: [c.teacher, store.term == "*" ? c.term : ""].filter { !$0.isEmpty }.joined(separator: " · "),
                                     selected: c.i == store.courseIndex, wrap: true) { EmptyView() } action: { if c.i != store.courseIndex { Task { await store.selectCourse(c.i) } } }
                        }
                        if store.shownCourses.isEmpty { Text("该学期没有课程。").font(.system(size: 13)).foregroundStyle(Color.ink3).frame(maxWidth: .infinity, alignment: .leading).padding(10) }
                    }.padding(.trailing, 2)
                }
            }
        .padding(.top, 8).padding(.leading, 20).opacity(store.coursesBusy ? 0.5 : 1).disabled(store.coursesBusy).allowsHitTesting(!store.coursesBusy).animation(snap, value: store.coursesBusy)
    }

    @ViewBuilder var right: some View {
        switch store.lessons {
        case .idle: Card { Waiting(text: "请在左侧选择课程", spinning: false) }
        case .loading: Card { Waiting(text: "正在读取该课程的回放…") }
        case .failed(let e): Card { errorBox(e) { if let c = store.courseIndex { Task { await store.selectCourse(c, refresh: true) } } } }
        case .ready(let ls): lessonCard(ls).transition(.opacity)
        }
    }

    func errorBox(_ e: ErrVal, retry: @escaping () -> Void) -> some View {
        VStack(spacing: 16) {
            Text(e.msg.isEmpty ? "发生错误" : e.msg).font(.system(size: 14)).foregroundStyle(Color.ink2).lineSpacing(4).multilineTextAlignment(.center).textSelection(.enabled)
            HStack(spacing: 10) {
                if e.kind == "login" {
                    Button("登录" + store.replayName) { store.beginReplayLogin() }.buttonStyle(Pill(kind: .primary))
                } else {
                    Button("重试", action: retry).buttonStyle(Pill(kind: .primary))
                }
            }
        }.frame(maxWidth: 520).frame(maxWidth: .infinity, maxHeight: .infinity).padding(.bottom, 40)
    }

    func lessonCard(_ ls: [Lesson]) -> some View {
        let ok = ls.filter(\.canPick), all = !ok.isEmpty && ok.allSatisfy { store.picked.contains($0.i) }
        func rank(_ l: Lesson) -> Int { l.have ? 3 : l.canPick ? 0 : l.queued ? 1 : 2 }      // 可以下载的 → 队列里的 → 还没下课的 → 已下载的
        let sorted = ls.enumerated().sorted { (rank($0.element), $0.offset) < (rank($1.element), $1.offset) }.map(\.element)
        return Card {
            HStack(spacing: 10) {
                if ok.isEmpty { Check(kind: .dash).help("没有可下载的新课次") }
                else { Button { withAnimation(snap) { if all { store.picked = [] } else { store.picked = Set(ok.map(\.i)) } } } label: { Check(kind: all ? .on : store.picked.isEmpty ? .off : .part) }.buttonStyle(.plain).controlHover(.check).help("全选 / 取消全选未下载的课次") }
                Text(store.course.map { $0.name.isEmpty ? $0.label : $0.name } ?? "").font(Layout.heading).lineLimit(1)
                Text("\(ls.count) 节 · " + (ok.isEmpty ? "没有可下载的新课次" : "\(ok.count) 节可下载") + (ls.contains(where: \.queued) ? " · \(ls.filter(\.queued).count) 节在队列中" : "")).font(.system(size: 13)).foregroundStyle(Color.ink3).monospacedDigit()
                Spacer()
            }.padding(.horizontal, 16).frame(height: 46).background(Color.panel2)
            Rectangle().fill(Color.line2).frame(height: 1)
            if ls.isEmpty { Text("该课程暂无可下载的回放。").foregroundStyle(Color.ink3).frame(maxWidth: .infinity, alignment: .leading).padding(16) }
            else { ScrollView { LazyVStack(spacing: 0) { ForEach(sorted) { l in
                LessonRow(lesson: l, on: store.picked.contains(l.i)) { withAnimation(snap) { if store.picked.contains(l.i) { store.picked.remove(l.i) } else { store.picked.insert(l.i) } } }
                    cancel: { if let j = l.job { store.send("app/cancel", ["job": j]) } }
                if l.id != sorted.last?.id { Rectangle().fill(Color.line2).frame(height: 1) }
            } } }.background(Color.rowBase).id(store.courseIndex) }
        }
    }

    func bar(_ ls: [Lesson]) -> some View {
        let n = store.picked.count, any = ls.contains(where: \.canPick), busy = !store.downloadQueue.isEmpty
        return BottomBar {
            Text("保存到").font(.system(size: 14)).foregroundStyle(Color.ink3)
            Text(store.saveFolder.map { ($0 as NSString).abbreviatingWithTildeInPath } ?? "尚未选择").font(.system(size: 14)).foregroundStyle(Color.ink2).lineLimit(1).truncationMode(.head).help(store.saveFolder ?? "")
            Button(store.saveFolder == nil ? "选择文件夹…" : "更改…") { store.chooseSaveFolder() }.buttonStyle(Pill(height: Layout.barControl))
            Spacer()
            Text(!any ? "没有可下载的课次" : store.saveFolder == nil ? "请先选择保存位置" : n == 0 ? (busy ? "下载进行中，可继续勾选课次加入队列" : "请先勾选课次") : "").font(.system(size: 14)).foregroundStyle(Color.ink2)
            Button((busy ? "加入队列" : "下载") + (n > 0 ? "（\(n) 节）" : "")) { Task { await store.startDownload() } }.buttonStyle(Pill(kind: .primary, height: Layout.barControl)).disabled(n == 0 || store.saveFolder == nil).monospacedDigit()
        }
    }
}

/// 按日期查看时的一行：课程名在上，节次、时间、教室在下
struct DayLessonRow: View {
    var lesson: DayLesson; var on: Bool; var tap: () -> Void; var cancel: () -> Void
    @State private var hover = false
    var body: some View {
        let l = lesson
        HStack(spacing: 14) {
            if l.canPick { Check(kind: on ? .on : .off) } else if l.have { Check(kind: .dash) } else { Color.clear.frame(width: 19, height: 19) }
            VStack(alignment: .leading, spacing: 3) {
                Text(l.course).font(.system(size: 14, weight: l.canPick ? .semibold : .regular)).foregroundStyle(l.canPick || l.queued ? Color.ink : Color.ink3).lineLimit(1)
                Text([l.period, l.begin.isEmpty ? "" : l.begin + "–" + l.end, l.room, l.teacher].filter { !$0.isEmpty }.joined(separator: " · "))
                    .font(.system(size: 13)).foregroundStyle(Color.ink3).monospacedDigit().lineLimit(1)
            }
            Spacer()
            if l.have { Text("已下载").font(.system(size: 12)).foregroundStyle(Color.ink3.opacity(0.8)) }
            else if l.queued {
                if l.running == true { Chip(text: "正在下载", tone: .run, spinning: true) } else { Chip(text: "排队中", icon: "clock") }
                if hover { Button(l.running == true ? "取消" : "移出队列", action: cancel).buttonStyle(Pill(kind: .danger, height: 26)).transition(.opacity) }
            }
            else if !l.ended || !l.replay { Text("暂无回放").font(.system(size: 13)).foregroundStyle(Color.ink3) }
        }
        .padding(.leading, 16).padding(.trailing, 18).frame(height: 56)
        .contentShape(Rectangle()).controlHover(.row(selected: l.canPick && on), active: l.canPick)
        .onTapGesture { if l.canPick { tap() } }.onHover { hover = $0 }.animation(.easeOut(duration: 0.12), value: hover)
        .help(l.folder.map { "保存到 " + ($0 as NSString).abbreviatingWithTildeInPath } ?? "")
    }
}

/// 月历：按星期对齐成七列（周一在最左），不显示星期几那一行。分成三个独立的块：
/// 上面一块只有一行，是当月第一周的前一周；中间一块是当月（第一周和最后一周里属于邻月的日子颜色淡一些）；下面一块只有一行，是当月最后一周的后一周。
/// 点到不属于当月的日子会翻到那个月。
struct DayCalendar: View {
    var month: String; var selected: String; var pick: (String) -> Void
    static let weekdays = ["一", "二", "三", "四", "五", "六", "日"]
    /// “11 月 11 日 周三”
    static func dayName(_ d: String) -> String {
        guard let date = Store.dayDate(d) else { return d }
        let c = Store.beijing.dateComponents([.month, .day, .weekday], from: date)
        return "\(c.month ?? 0) 月 \(c.day ?? 0) 日 周" + weekdays[((c.weekday ?? 2) + 5) % 7]
    }
    /// 年份下拉：今年和前三年；正在显示的年份不在其中时也加进去
    static func yearOptions(including current: String) -> [Int] {
        let now = Int(Store.dayString(Date()).prefix(4)) ?? 2026, shown = Int(current.prefix(4)) ?? now
        return Array(Set(((now - 3)...now).map { $0 } + [shown])).sorted(by: >)
    }
    struct Cell: Identifiable { var id: String; var day: Int }
    /// 三块各自的日子（都是整周，个数是 7 的倍数）
    var blocks: [[Cell]] {
        let cal = Store.beijing
        guard let first = Store.dayDate(month + "-01"), let span = cal.range(of: .day, in: .month, for: first),
              let last = cal.date(byAdding: .day, value: span.count - 1, to: first) else { return [] }
        func add(_ d: Date, _ n: Int) -> Date { cal.date(byAdding: .day, value: n, to: d) ?? d }
        func column(_ d: Date) -> Int { (cal.component(.weekday, from: d) + 5) % 7 }               // 周一 = 0
        func block(_ from: Date, _ count: Int) -> [Cell] { (0..<count).map { k in let d = add(from, k); return Cell(id: Store.dayString(d), day: cal.component(.day, from: d)) } }
        let start = add(first, -column(first)), end = add(last, 6 - column(last))                   // 当月第一周的周一、最后一周的周日
        let weeks = (Int(end.timeIntervalSince(start) / 86400 + 0.5) + 1) / 7
        return [block(add(start, -7), 7), block(start, weeks * 7), block(add(end, 1), 7)]
    }
    var body: some View {
        let today = Store.dayString(Date()), parts = blocks
        VStack(spacing: 8) {
            ForEach(Array(parts.enumerated()), id: \.offset) { _, cells in
                VStack(spacing: 0) {
                    ForEach(0..<(cells.count / 7), id: \.self) { w in
                        HStack(spacing: 0) { ForEach(cells[(w * 7)..<(w * 7 + 7)]) { c in
                            DayCell(day: c.day, inMonth: c.id.hasPrefix(month), today: c.id == today, selected: c.id == selected) { pick(c.id) }
                        } }
                    }
                }
                .padding(.horizontal, 8).padding(.vertical, 6).background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Color.panel))
                .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(Color.line.opacity(0.9), lineWidth: 1))
            }
        }
        .animation(snap, value: month)
    }
}
struct DayCell: View {
    var day: Int; var inMonth: Bool; var today: Bool; var selected: Bool; var tap: () -> Void
    var body: some View {
        Button(action: tap) {
            Text("\(day)").font(.system(size: 13, weight: selected || today ? .semibold : .regular)).monospacedDigit()
                .foregroundStyle(selected ? Color.accentInk : today ? Color.accent : inMonth ? Color.ink : Color.ink3.opacity(0.6))
                .frame(width: 28, height: 28)
                .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(selected ? Color.accent : .clear))
                .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).strokeBorder(today && !selected ? Color.accent.opacity(0.55) : .clear, lineWidth: 1))
                .frame(maxWidth: .infinity).frame(height: 31).contentShape(Rectangle())
        }.buttonStyle(.plain).controlHover()
    }
}

struct LessonRow: View {
    var lesson: Lesson; var on: Bool; var tap: () -> Void; var cancel: () -> Void
    @State private var hover = false
    var body: some View {
        let l = lesson
        HStack(spacing: 14) {
            if l.canPick { Check(kind: on ? .on : .off) } else if l.have { Check(kind: .dash) } else { Color.clear.frame(width: 19, height: 19) }
            Text(l.title).font(.system(size: 14, weight: l.canPick ? .semibold : .regular)).foregroundStyle(l.canPick || l.queued ? Color.ink : Color.ink3).monospacedDigit().lineLimit(1)
            Spacer()
            if l.have { Text("已下载").font(.system(size: 12)).foregroundStyle(Color.ink3.opacity(0.8)) }
            else if l.queued {
                if l.running == true { Chip(text: "正在下载", tone: .run, spinning: true) } else { Chip(text: "排队中", icon: "clock") }
                if hover { Button(l.running == true ? "取消" : "移出队列", action: cancel).buttonStyle(Pill(kind: .danger, height: 26)).transition(.opacity) }
            }
            else if !l.ended { Text("暂无回放").font(.system(size: 13)).foregroundStyle(Color.ink3) }
        }
        .padding(.leading, 16).padding(.trailing, 18).frame(height: 44)
        .contentShape(Rectangle()).controlHover(.row(selected: l.canPick && on), active: l.canPick)
        .onTapGesture { if l.canPick { tap() } }.onHover { hover = $0 }.animation(.easeOut(duration: 0.12), value: hover)
    }
}

/// 下载队列（下载页右上方）：正在下的一节在最前，后面是排队的；下不成的留在最后，可以重试
struct DownloadJobs: View {
    @ObservedObject var store: Store
    var body: some View {
        let queue = store.downloadQueue, failed = store.jobs.filter { $0.kind == "dl" && $0.status == "failed" }
        let waiting = queue.filter { $0.status == "queued" }
        if !queue.isEmpty || !failed.isEmpty {
            Card {
                HStack(spacing: 10) {
                    Text(queue.isEmpty ? "下载未完成" : "下载队列").font(Layout.heading)
                    if !queue.isEmpty { Text("正在下载 \(queue.count - waiting.count) 节" + (waiting.isEmpty ? "" : "，排队 \(waiting.count) 节")).font(.system(size: 13)).foregroundStyle(Color.ink3).monospacedDigit() }
                    Spacer()
                    if queue.isEmpty { Button("清除") { store.send("app/clear", ["kind": "dl"]) }.buttonStyle(Pill(kind: .ghost, height: 28)) }
                    else if queue.count > 1 { Button("全部取消") { queue.forEach { store.send("app/cancel", ["job": $0.id]) } }.buttonStyle(Pill(kind: .danger, height: 28)) }
                }.padding(.leading, 16).padding(.trailing, 10).frame(height: 46).background(Color.panel2)
                ScrollView {
                    VStack(spacing: 0) {
                        ForEach(queue + failed) { j in
                            Rectangle().fill(Color.line2).frame(height: 1)
                            HStack(spacing: 12) {
                                if j.status == "queued" {
                                    Text("\((waiting.firstIndex { $0.id == j.id } ?? 0) + 1)").font(.system(size: 12, weight: .semibold)).foregroundStyle(Color.ink3).monospacedDigit()
                                        .frame(width: 22, height: 22).background(Circle().fill(Color.line2))
                                } else if j.status == "running" { ProgressView().controlSize(.small).frame(width: 22, height: 22) }
                                else { Image(systemName: "exclamationmark.triangle.fill").font(.system(size: 13)).foregroundStyle(Color.bad).frame(width: 22, height: 22) }
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(j.title).font(.system(size: 14, weight: .semibold)).lineLimit(1)
                                    if j.status == "running" {
                                        Text(j.msg).font(.system(size: 12)).foregroundStyle(Color.accent).lineLimit(1).monospacedDigit()
                                        ProgressView(value: max(0.02, j.progress)).progressViewStyle(.linear).tint(Color.accentMark).frame(height: 4)
                                    } else if j.status == "queued" { Text("排队中").font(.system(size: 12)).foregroundStyle(Color.ink3) }
                                    else { Text(String((j.msg.split(separator: "\n").first ?? "").prefix(70))).font(.system(size: 12)).foregroundStyle(Color.bad).lineLimit(1).help(j.msg) }
                                }
                                Spacer(minLength: 0)
                                if j.status == "running" { Button("取消") { store.send("app/cancel", ["job": j.id]) }.buttonStyle(Pill(kind: .danger, height: 28)) }
                                else if j.status == "queued" { Button("移出队列") { store.send("app/cancel", ["job": j.id]) }.buttonStyle(Pill(kind: .ghost, height: 28)).foregroundStyle(Color.ink2) }
                                else if j.err_kind == "login" { Button("重新登录") { store.beginReplayLogin() }.buttonStyle(Pill(kind: .primary, height: 28)) }
                                else { Button("重试") { store.send("app/replay/retry", ["job": j.id]) }.buttonStyle(Pill(height: 28)) }
                            }.padding(.leading, 16).padding(.trailing, 10).padding(.vertical, 9)
                        }
                    }
                }.frame(maxHeight: 210).fixedSize(horizontal: false, vertical: true)          // 队列长了只在这一块里滚动，不把课次列表挤没
            }.transition(.opacity)
        }
    }
}

// MARK: 设置

struct SettingsPage: View {
    @ObservedObject var store: Store
    private static let versionLabel = (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String).map { "v" + $0 }
    static let tabs: [(title: String, sub: String, doc: String?)] = [
        ("设置", "主题颜色、截取与转录", nil), ("使用说明", "准备工作与操作步骤", "使用说明"), ("工作原理", "板书、幻灯片、转录的处理方式", "工作原理"), ("条款与开源", "MIT 许可证、第三方声明", "使用条款与开源说明"),
    ]
    var body: some View {
        HStack(alignment: .top, spacing: 16) {
            VStack(alignment: .leading, spacing: 4) {
                ForEach(Array(Self.tabs.enumerated()), id: \.offset) { k, tab in
                    SideItem(title: tab.title, subtitle: tab.sub, selected: store.settingsTab == k,
                             titleDetail: k == 0 ? Self.versionLabel : nil) { EmptyView() } action: { withAnimation(snap) { store.settingsTab = k } }
                }
                Spacer(minLength: 0)
                if store.settingsTab == 0 {
                    HStack(spacing: 6) {
                        LocalRefreshButton(store: store)
                        if let status = store.updateStatus {
                            Text(status).font(.system(size: 13)).foregroundStyle(Color.ink2).lineLimit(1)
                        }
                    }
                }
            }.padding(.top, 8).padding(.leading, 20).padding(.bottom, 12).frame(width: 256)
            Group {
                if store.settingsTab == 1 {
                    let url = store.api.url("guide/index.html", ["theme": store.theme])
                    Card { WebPane(url: url) { store.settingsTab = 0 } }.transition(.opacity)
                } else if let doc = Self.tabs[min(store.settingsTab, Self.tabs.count - 1)].doc {  // 工作原理、条款与开源
                    Card { ScrollView { DocView(text: store.document(doc)).frame(maxWidth: 720, alignment: .leading).padding(.horizontal, 28).padding(.vertical, 26).frame(maxWidth: .infinity, alignment: .center) } }.id(doc).transition(.opacity)
                } else { options.transition(.opacity) }
            }.padding(.top, 8).padding(.trailing, 20).padding(.bottom, 16).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        }
    }
    // 分组标题独占一列，色样、勾选框和操作按钮从同一位置开始。
    private var options: some View {
        Card {
            ScrollView {
                if let s = store.state {
                    VStack(alignment: .leading, spacing: 0) {
                        section("主题颜色") { swatches }
                        rule
                        section("截取关键帧") { capture(s) }
                        rule
                        VStack(spacing: 12) {
                            section("语音转录") { keyFile(s) }
                            section("回放来源") { replay(s) }
                        }
                        rule
                        section("确认提示") { confirmations(s) }
                        rule
                        section("依赖组件") { ComponentList(store: store) }
                    }.padding(.horizontal, 24).padding(.vertical, 20)
                }
            }
        }
    }

    private var rule: some View {
        Rectangle().fill(Color.line2).frame(height: 1).padding(.vertical, 16)
    }

    private func section<C: View>(_ title: String, @ViewBuilder _ content: () -> C) -> some View {
        HStack(alignment: .top, spacing: 16) {
            Text(title).font(Layout.heading).frame(width: 112, height: 32, alignment: .leading)
            content().frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func capture(_ s: AppState) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Toggle2(title: "并行处理", note: "同时处理 2 个视频", on: Binding(get: { s.parallel > 1 }, set: { store.send("app/settings", ["parallel": $0 ? 2 : 1]) }),
                    tip: "关闭时逐个截取。并行处理会增加处理器负荷", plain: true, trailingNote: true)
            Toggle2(title: "过热保护", note: heatNote, on: Binding(get: { s.heat_limit != 0 }, set: { store.send("app/settings", ["heat_limit": $0 ? captureHeatLimit : 0]) }),
                    tip: heatTip, plain: true, trailingNote: true)
            Toggle2(title: "快速模式", note: fastNote, on: Binding(get: { s.fast == true }, set: { store.send("app/settings", ["fast": $0]) }),
                    tip: fastTip, plain: true, trailingNote: true)
            Toggle2(title: "预设布局", note: presetNote, on: Binding(get: { s.preset != false }, set: { store.send("app/settings", ["preset": $0]) }),
                    tip: presetTip, plain: true, trailingNote: true)
        }
    }

    private func keyFile(_ s: AppState) -> some View {
        HStack(spacing: 14) {
            SettingsAction(title: (s.key.file ?? "").isEmpty ? "选择密钥…" : "更换密钥…") { store.chooseKeyFile() }
                .help("选择从百炼控制台下载的 CSV 文件")
            if let file = s.key.file, !file.isEmpty {
                Button("移除") { store.send("app/keyfile", ["clear": true]) }.buttonStyle(Pill(kind: .danger, height: 32)).fixedSize().help("仅移除对该文件的引用，文件本身不会被删除")
                detail(s.key.ok ? file : "密钥文件无效，请重新选择").help("\(file)\n仅记录文件位置，不保存其内容")
            }
        }
    }

    private func replay(_ s: AppState) -> some View {
        HStack(spacing: 14) {
            SettingsAction(title: "选择脚本…") { store.chooseReplayScript() }
                .help("选择其他回放来源的脚本，仅记录脚本位置")
            let script = s.replay_script ?? ""
            let source = store.haoxue ? (script.isEmpty ? "好学" : "好学 · \(script)") : "教学网（内置）"
            Button("重置") { store.chooseReplayScript(clear: true) }
                .buttonStyle(Pill(kind: .ghost, height: 32)).fixedSize()
                .disabled(!store.haoxue).help("恢复内置教学网，保留脚本文件")
            detail(source).help(source)
        }
    }

    private func detail(_ text: String) -> some View {
        Text(text).font(.system(size: 13)).foregroundStyle(Color.ink3).lineLimit(1).truncationMode(.middle)
            .frame(maxWidth: .infinity, alignment: .trailing)
    }

    private func confirmations(_ s: AppState) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Toggle2(title: "截取关键帧前确认选项", on: Binding(get: { s.ask_board != false }, set: { store.send("app/settings", ["ask_board": $0]) }),
                    tip: "开始截取前弹出选项窗口，可临时调整过热保护、快速模式和预设布局", plain: true)
            Toggle2(title: "删除板书或幻灯片前确认", on: Binding(get: { s.ask_drop != false }, set: { store.send("app/settings", ["ask_drop": $0]) }),
                    tip: "在查看页删除板书或幻灯片前确认。图片文件不会被删除，可随时恢复", plain: true)
            Toggle2(title: "提交语音转录前确认", on: Binding(get: { s.ask_trans == true }, set: { store.send("app/settings", ["ask_trans": $0]) }),
                    tip: "默认关闭：直接提交，使用各文件夹已保存的提示词。提交后即消耗额度或产生费用", plain: true)
        }
    }

    private var swatches: some View {
        HStack(spacing: 7) {
            ForEach(Theme.all) { th in
                let on = store.theme == th.id
                let ink = th.mark
                Button { store.tapTheme(th.id) } label: {
                    Circle().fill(on ? ink : ink.opacity(0.22))
                        .frame(width: 22, height: 22)
                        .overlay {
                            if on {
                                Image(systemName: "checkmark").font(.system(size: 10, weight: .heavy))
                                    .foregroundStyle(Color.dyn(0xffffff, th.inkDark))
                            } else {
                                Circle().strokeBorder(ink.opacity(0.30), lineWidth: 1)
                            }
                        }
                        .frame(width: 32, height: 32).contentShape(Rectangle())
                }.buttonStyle(.plain).controlHover(.swatch(ink)).accessibilityLabel(th.name)
                    .accessibilityAddTraits(on ? .isSelected : [])
            }
        }.padding(.leading, -4)   // 色圈左缘和勾选框对齐，保留 32 点点击范围
    }
}

/// 设置页的常用操作排成一列，按钮宽度不随文件名变化。
private struct SettingsAction: View {
    let title: String
    let action: () -> Void
    var body: some View {
        Button(action: action) { Text(title).frame(width: 82) }
            .buttonStyle(Pill(height: 32)).fixedSize()
    }
}

private struct LocalRefreshButton: View {
    @ObservedObject var store: Store
    @State private var hover = false
    var body: some View {
        let busy = store.refreshing || store.updateStatus != nil
        let available = !busy && store.state != nil
        let lit = available && hover
        Button { Task { await store.refreshSettings() } } label: {
            Group {
                if busy { ProgressView().controlSize(.small) }
                else { Image(systemName: "arrow.clockwise").font(.system(size: 14, weight: .medium)) }
            }
            .frame(width: 32, height: 32)
            .foregroundStyle(lit ? Color.accent : Color.ink2)
            .background(RoundedRectangle(cornerRadius: 8).fill(lit ? Color.accentSoft : .clear))
            .frame(width: 38, height: Layout.barControl).contentShape(Rectangle())
        }
        .buttonStyle(.plain).disabled(!available)
        .background { if lit { HandCursor().allowsHitTesting(false) } }
        .onHover { hover = $0 }
        .help(store.refreshHint).accessibilityLabel(store.refreshHint)
    }
}

// MARK: 依赖组件（设置页最下面一栏）

private struct ComponentList: View {
    @ObservedObject var store: Store
    var body: some View {
        Group {
            if let c = store.components {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(c.items) { x in
                        let j = c.jobs[x.id], active = j?.active == true, failed = j?.status == "failed"
                        // 正在安装时是进度，出错时是原因，已有时是版本或来源，缺少时是用途
                        let info = active ? (j?.message ?? "") : failed ? (j?.error ?? "") : x.ready ? (x.version.isEmpty ? x.detail : "版本 " + x.version) : x.description
                        row(x.title, info: info, bad: failed && !active, spinning: active) {
                            if active { Button("取消") { store.cancelComponent(x.id) }.buttonStyle(Pill(height: 32)) }
                            else if x.ready { Text("已就绪").font(.system(size: 13)).foregroundStyle(Color.ink3) }
                            else { Button(failed || j?.status == "canceled" ? "重试" : "安装") { store.installComponents([x.id]) }.buttonStyle(Pill(height: 32)).disabled(!x.can_install || c.checking).help(x.how) }
                        }
                    }
                }
                .help("Python \(c.python.version)，组件保存在 \((c.root as NSString).abbreviatingWithTildeInPath)")
            } else {
                HStack(spacing: 8) { ProgressView().controlSize(.small); Text("正在检查…").font(.system(size: 13)).foregroundStyle(Color.ink3) }.frame(height: 32)
            }
        }
        .task {
            while !Task.isCancelled {
                if !store.refreshing { await store.loadComponents() }
                try? await Task.sleep(nanoseconds: 1_200_000_000)
            }
        }
    }

    private func row<A: View>(_ title: String, info: String, bad: Bool, spinning: Bool, @ViewBuilder action: () -> A) -> some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.system(size: 14, weight: .medium)).frame(height: 20)
                HStack(spacing: 6) {
                    if spinning { ProgressView().controlSize(.mini) }
                    Text(info).font(.system(size: 13)).foregroundStyle(bad ? Color.bad : Color.ink3)
                        .lineLimit(1).truncationMode(.tail).help(info)
                }.frame(minHeight: 18)
            }
            .padding(.vertical, 6).frame(maxWidth: .infinity, alignment: .leading)
            action().fixedSize()
        }
    }
}

// MARK: 说明文档（简单的 Markdown：标题、列表、引用、表格、代码块、段落）

struct DocView: View {
    var text: String
    enum Block { case h(Int, String), p(String), li(String, String), quote(String), code(String), table([[String]]) }
    var blocks: [Block] {
        var out = [Block](), para = [String](), code: [String]? = nil, rows = [[String]]()
        func flush() { if !para.isEmpty { out.append(.p(para.joined(separator: ""))); para = [] }; if !rows.isEmpty { out.append(.table(rows)); rows = [] } }
        for raw in text.components(separatedBy: "\n") {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.hasPrefix("```") { if let c = code { out.append(.code(c.joined(separator: "\n"))); code = nil } else { flush(); code = [] }; continue }
            if code != nil { code!.append(raw); continue }
            if line.hasPrefix("|") {
                if !para.isEmpty { flush() }
                let cells = line.trimmingCharacters(in: CharacterSet(charactersIn: "|")).components(separatedBy: "|").map { $0.trimmingCharacters(in: .whitespaces) }
                if !cells.allSatisfy({ !$0.isEmpty && $0.allSatisfy { "-: ".contains($0) } }) { rows.append(cells) }
                continue
            }
            if line.isEmpty { flush(); continue }
            if line.hasPrefix("#") { flush(); let n = line.prefix { $0 == "#" }.count; out.append(.h(n, String(line.dropFirst(n)).trimmingCharacters(in: .whitespaces))); continue }
            if line.hasPrefix(">") { flush(); out.append(.quote(String(line.dropFirst()).trimmingCharacters(in: .whitespaces))); continue }
            if line.hasPrefix("- ") || line.hasPrefix("* ") { flush(); out.append(.li("•", String(line.dropFirst(2)))); continue }
            if let dot = line.firstIndex(of: "."), line[..<dot].allSatisfy(\.isNumber), !line[..<dot].isEmpty, line[line.index(after: dot)...].hasPrefix(" ") {
                flush(); out.append(.li(String(line[...dot]), String(line[line.index(dot, offsetBy: 2)...]))); continue
            }
            para.append(line)
        }
        flush(); if let c = code { out.append(.code(c.joined(separator: "\n"))) }
        return out
    }
    func inline(_ s: String) -> AttributedString {
        (try? AttributedString(markdown: s, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace))) ?? AttributedString(s)
    }
    var body: some View {
        let bs = blocks
        func afterList(_ i: Int) -> Bool { if i > 0, case .li = bs[i - 1] { return true }; return false }
        return VStack(alignment: .leading, spacing: 0) {
            ForEach(Array(bs.enumerated()), id: \.offset) { i, b in
                switch b {
                case .h(let n, let s):
                    Text(inline(s)).font(.system(size: n == 1 ? 22 : n == 2 ? 16.5 : 14.5, weight: n == 1 ? .bold : .semibold)).padding(.top, n == 1 ? 0 : n == 2 ? 22 : 14).padding(.bottom, n == 1 ? 12 : 8)
                case .p(let s): Text(inline(s)).font(.system(size: 14)).foregroundStyle(Color.ink).lineSpacing(5).padding(.top, afterList(i) ? 6 : 0).padding(.bottom, 10)
                case .li(let mark, let s):
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text(mark).font(.system(size: 14)).foregroundStyle(Color.ink3).monospacedDigit().frame(width: 20, alignment: .trailing)
                        Text(inline(s)).font(.system(size: 14)).lineSpacing(5)
                    }.padding(.bottom, 6)
                case .quote(let s):
                    Text(inline(s)).font(.system(size: 14)).foregroundStyle(Color.ink2).lineSpacing(4).padding(.horizontal, 14).padding(.vertical, 10).frame(maxWidth: .infinity, alignment: .leading)
                        .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(Color.line2.opacity(0.6))).padding(.bottom, 12)
                case .code(let s):
                    Text(s).font(.system(size: 13, design: .monospaced)).foregroundStyle(Color.ink2).padding(12).frame(maxWidth: .infinity, alignment: .leading)
                        .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(Color.line2.opacity(0.6))).padding(.bottom, 12)
                case .table(let rows):
                    Grid(alignment: .topLeading, horizontalSpacing: 18, verticalSpacing: 0) {
                        ForEach(Array(rows.enumerated()), id: \.offset) { r, cells in
                            GridRow { ForEach(Array(cells.enumerated()), id: \.offset) { _, c in
                                Text(inline(c)).font(.system(size: 14, weight: r == 0 ? .semibold : .regular)).foregroundStyle(r == 0 ? Color.ink2 : Color.ink).lineSpacing(3).padding(.vertical, 8)
                            } }
                            if r < rows.count - 1 { Rectangle().fill(Color.line2).frame(height: 1).gridCellUnsizedAxes(.horizontal) }
                        }
                    }.padding(.bottom, 12)
                }
            }
        }.textSelection(.enabled)
    }
}

/// 嵌在窗口里的网页：看板书 / 时间轴 / 转写稿 / 框选位置。网页里点“返回”（或框选页点“完成”）就调 onClose
struct WebPane: View {
    var url: URL; var onClose: () -> Void
    @State private var phase = WebPhase.loading
    var body: some View {
        ZStack {
            WebPaneCore(url: url, onClose: onClose, phase: $phase).opacity(phase == .ready ? 1 : 0)
            if phase == .loading {                                   // 页面出来之前在正中间给个提示，不留一片空白
                VStack(spacing: 10) { ProgressView().controlSize(.small); Text("正在载入…").font(.system(size: 13)).foregroundStyle(Color.ink3) }
            } else if phase == .failed {
                VStack(spacing: 12) {
                    Text("页面未能载入").font(.system(size: 15, weight: .medium))
                    Text("后台程序可能正忙或已退出。").font(.system(size: 13)).foregroundStyle(Color.ink3)
                    HStack(spacing: 10) { Button("返回") { onClose() }.buttonStyle(Pill()); Button("重试") { phase = .loading }.buttonStyle(Pill(kind: .primary)) }
                }
            }
        }
    }
}
enum WebPhase { case loading, ready, failed }

struct WebPaneCore: NSViewRepresentable {
    var url: URL; var onClose: () -> Void; @Binding var phase: WebPhase
    func makeCoordinator() -> Coordinator { Coordinator(onClose, url: url, phase: $phase) }
    func makeNSView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.userContentController.addScriptMessageHandler(context.coordinator, contentWorld: .page, name: "native")
        let web = WKWebView(frame: .zero, configuration: config)
        web.navigationDelegate = context.coordinator; web.uiDelegate = context.coordinator
        web.setValue(false, forKey: "drawsBackground")              // 载入前透出页面底色，不闪白
        web.load(URLRequest(url: url))
        return web
    }
    func updateNSView(_ web: WKWebView, context: Context) {
        let c = context.coordinator; c.onClose = onClose
        if phase == .loading, c.failed { c.failed = false; c.retries = 0; web.load(URLRequest(url: url)) }      // 点了“重试”
    }
    static func dismantleNSView(_ web: WKWebView, coordinator: Coordinator) {
        coordinator.closed = true; web.navigationDelegate = nil; web.uiDelegate = nil      // 之后载入空白页不再经过下面的判断，否则会被当成“返回”，把刚打开的另一个页面关掉
        web.configuration.userContentController.removeScriptMessageHandler(forName: "native", contentWorld: .page)
        web.loadHTMLString("", baseURL: nil)                         // 停掉还在播的视频
    }
    final class Coordinator: NSObject, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandlerWithReply {
        var onClose: () -> Void
        let url: URL; var phase: Binding<WebPhase>
        var closed = false, failed = false, retries = 0
        init(_ c: @escaping () -> Void, url: URL, phase: Binding<WebPhase>) { onClose = c; self.url = url; self.phase = phase }
        private func set(_ p: WebPhase) { DispatchQueue.main.async { if !self.closed, self.phase.wrappedValue != p { self.phase.wrappedValue = p } } }
        /// 没载入成功：先自己重试两次，还不行就显示“页面未能载入”
        private func retry(_ web: WKWebView) {
            guard !closed else { return }
            if retries < 2 { retries += 1; DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { if !self.closed { web.load(URLRequest(url: self.url)) } } }
            else { failed = true; set(.failed) }
        }
        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { retries = 0; set(.ready) }
        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
            if (error as NSError).code == NSURLErrorCancelled { return }
            retry(webView)
        }
        func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
            if (error as NSError).code == NSURLErrorCancelled { return }
            retry(webView)
        }
        /// 网页进程被系统结束（内存紧张时会发生）：页面会变成一片空白，重新载入
        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { set(.loading); retry(webView) }
        func userContentController(_ c: WKUserContentController, didReceive message: WKScriptMessage, replyHandler: @escaping (Any?, String?) -> Void) {
            if let body = message.body as? [String: Any], body["cmd"] as? String == "close" { DispatchQueue.main.async { if !self.closed { self.onClose() } } }
            replyHandler(NSNull(), nil)
        }
        // 框选页面点“完成”会回到首页：在这里就是返回
        func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            if let u = action.request.url, u.scheme == "http", u.path == "/" || u.path.isEmpty, !(u.query ?? "").contains("view="), action.targetFrame?.isMainFrame == true {
                decisionHandler(.cancel); DispatchQueue.main.async { if !self.closed { self.onClose() } }; return
            }
            decisionHandler(.allow)
        }
        // 要“新开窗口”的链接交给默认浏览器
        func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
            if let url = action.request.url { NSWorkspace.shared.open(url) }
            return nil
        }
    }
}

// MARK: 弹出的两个窗口

struct Editor: View {
    @Binding var text: String; var placeholder: String; var height: CGFloat
    @Environment(\.isEnabled) private var enabled
    @State private var hover = false
    var body: some View {
        ZStack(alignment: .topLeading) {
            TextEditor(text: $text).font(.system(size: 14)).scrollContentBackground(.hidden).padding(6)
            if text.isEmpty { Text(placeholder).font(.system(size: 14)).foregroundStyle(Color.ink3).padding(.horizontal, 11).padding(.vertical, 6).allowsHitTesting(false) }
        }
        .frame(height: height).background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(Color.panel))
        .overlay(RoundedRectangle(cornerRadius: 9, style: .continuous).strokeBorder(hover && enabled ? Color.ink3 : Color.line, lineWidth: 1).allowsHitTesting(false))
        .onHover { hover = $0 }
    }
}

struct SheetFrame<C: View>: View {
    var title: String; var ok: String; var width: CGFloat = 600; var skip: Binding<Bool>? = nil; var onOK: () -> Void; var onCancel: () -> Void     // skip：底栏左边的“以后不再提示”
    @ViewBuilder var content: C
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(title).font(.system(size: 17, weight: .bold)).padding(.horizontal, 22).padding(.top, 20).padding(.bottom, 12)
            VStack(alignment: .leading, spacing: 14) { content }.padding(.horizontal, 22).padding(.bottom, 18)
            Rectangle().fill(Color.line2).frame(height: 1)
            HStack(spacing: 10) {
                if let skip { Toggle2(title: "以后不再提示", on: skip, tip: "可在设置中重新开启", plain: true) }
                Spacer()
                Button("取消", action: onCancel).buttonStyle(Pill()).keyboardShortcut(.cancelAction)
                Button(ok, action: onOK).buttonStyle(Pill(kind: .primary)).keyboardShortcut(.defaultAction)
            }.padding(.horizontal, 22).padding(.vertical, 14)
        }.frame(width: width).background(Color.bg).foregroundStyle(Color.ink)
    }
}
func fieldLabel(_ a: String, _ b: String) -> some View {
    HStack(alignment: .firstTextBaseline, spacing: 8) { Text(a).font(.system(size: 14, weight: .semibold)); Text(b).font(.system(size: 13)).foregroundStyle(Color.ink3) }
}

/// 截取关键帧前的确认：这里的选择只对这一次有效，不改设置
struct CaptureSheet: View {
    @ObservedObject var store: Store
    var plan: Plan
    @State private var fast = false
    @State private var preset = true
    @State private var heat = true
    @State private var skip = false
    var body: some View {
        SheetFrame(title: "确认截取关键帧", ok: "开始截取 \(plan.board.count) 个视频", width: 460, skip: $skip, onOK: {
            if skip { store.send("app/settings", ["ask_board": false]) }
            store.boardOpts = ["what": "auto", "fast": fast, "preset": preset, "heat": heat ? captureHeatLimit : 0]
            store.boardPlan = nil; Task { await store.continueStart(plan) }
        }, onCancel: { store.boardPlan = nil }) {
            VStack(alignment: .leading, spacing: 4) {
                Toggle2(title: "过热保护", on: $heat, tip: "", plain: true)
                Toggle2(title: "快速模式", on: $fast, tip: "", plain: true)
                Toggle2(title: "预设布局", on: $preset, tip: "", plain: true)
            }
        }
        .onAppear { fast = store.state?.fast == true; preset = store.state?.preset != false; heat = store.state?.heat_limit != 0 }
    }
}

/// 启用提交前确认时，先核对语音转录的用量与提示词。
struct TransSheet: View {
    @ObservedObject var store: Store
    var plan: Plan
    @State private var contexts = [String: String]()
    @State private var skip = false
    var body: some View {
        let vs = plan.trans.compactMap(store.video), folders = Array(Set(vs.map(\.folder))).sorted()
        let total = vs.reduce(0.0) { $0 + $1.dur }
        let repeated = plan.retry?.count ?? 0
        let cost = plan.estimate.map { "未抵扣试用额度时，费用约 \($0) 元。" } ?? "时长尚未确定，转录可能产生费用。"
        SheetFrame(title: "确认语音转录", ok: repeated > 0 ? "确认提交并重试" : "确认转录 \(vs.count) 个视频", skip: repeated > 0 ? nil : $skip, onOK: {
            var c = [String: String](); for f in folders { c[f] = (contexts[f] ?? "").trimmingCharacters(in: .whitespacesAndNewlines) }
            if skip { store.send("app/settings", ["ask_trans": false]) }
            store.transPlan = nil; Task { await store.start(plan: plan, contexts: c) }
        }, onCancel: { store.transPlan = nil }) {
            let duration = plan.estimate == nil ? "" : "，共约 " + videoDuration(total)
            let warning = repeated > 0 ? "其中 \(repeated) 个任务此前失败或已取消，重新提交可能再次收费。" : ""
            Text("将向阿里云百炼（北京）提交 \(vs.count) 个视频的音频" + duration + "。" + cost + warning)
                .font(.system(size: 14)).foregroundStyle(Color.warn).lineSpacing(3).padding(12).frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(Color.warn.opacity(0.13)))
            let fields = VStack(alignment: .leading, spacing: 14) {
                ForEach(folders, id: \.self) { f in
                    VStack(alignment: .leading, spacing: 6) {
                        fieldLabel(store.name(of: f) + " 的提示词", "填写课程名称和常用术语，可留空")
                        Editor(text: Binding(get: { contexts[f] ?? "" }, set: { contexts[f] = String($0.prefix(300)) }), placeholder: "例如：微积分，函数、极限、导数、定积分", height: 70)
                    }
                }
            }
            if folders.count > 2 {
                ScrollView { fields }.frame(height: 250)
            } else { fields }
            if !plan.reuse.isEmpty { Text("另有 \(plan.reuse.count) 个视频将从本机恢复转写稿，无需上传。").font(.system(size: 13)).foregroundStyle(Color.ink2) }
        }
        .onAppear { for f in folders { contexts[f] = store.state?.contexts[f] ?? "" } }
    }
}

/// 一个文件夹的转录提示词和热词
struct PromptSheet: View {
    @ObservedObject var store: Store
    var folder: String
    @State private var context = ""
    @State private var hotwords = ""
    @State private var loaded = false
    var body: some View {
        SheetFrame(title: "转录提示词和热词 · " + store.name(of: folder), ok: "保存", onOK: {
            Task {
                let r: Reply? = try? await store.api.post("app/prompt", ["folder": folder, "context": context, "hotwords": hotwords])
                store.promptFolder = nil; store.show(r?.ok == true ? "已保存" : (r?.error?.msg ?? "保存失败"))
            }
        }, onCancel: { store.promptFolder = nil }) {
            VStack(alignment: .leading, spacing: 6) {
                fieldLabel("提示词", "课程名称及主要内容，转录时随音频一并提交")
                Editor(text: Binding(get: { context }, set: { context = String($0.prefix(300)) }), placeholder: "例如：微积分，函数、极限、导数、定积分", height: 70)
            }
            VStack(alignment: .leading, spacing: 6) {
                fieldLabel("热词", "容易识别错误的术语和人名，每行一个，中英文均可")
                Editor(text: $hotwords, placeholder: "极限\n导数\nIntegral", height: 150)
            }
            Text("对此文件夹中所有视频此后提交的转录生效。热词保存在此文件夹的 hotwords.txt 中。").font(.system(size: 13)).foregroundStyle(Color.ink3)
        }
        .disabled(!loaded)
        .task {
            let r: PromptReply? = try? await store.api.get("app/prompt", ["folder": folder])
            context = r?.context ?? ""; hotwords = r?.hotwords ?? ""; loaded = true
        }
    }
}
