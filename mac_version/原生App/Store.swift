// 芥子听课 · 数据层
//
// 界面背后的事仍由 app.py 完成；这里只负责和它通信（本机 HTTP），把状态变成界面能直接用的样子。
// 接口和网页版（app_ui.html）用的是同一套。

import Cocoa
import SwiftUI

// MARK: 和 app.py 约定的数据

struct Board: Decodable, Equatable { var done: Bool; var boards: Int; var slides: Int; var timeline: Bool }
struct Trans: Decodable, Equatable { var done: Bool; var has: Bool }
struct Video: Decodable, Equatable, Identifiable {
    var id: String; var name: String; var stem: String; var folder: String; var dur: Double
    var board: Board; var trans: Trans; var regions: String?

    /// 将课程名与录像日期、节次分开显示。
    var nice: (title: String, course: String) {
        let pattern = #"^(.*?)[_ ](\d{4})-(\d{2})-(\d{2})[_ ]?(.*)$"#
        guard let re = try? NSRegularExpression(pattern: pattern),
              let m = re.firstMatch(in: stem, range: NSRange(stem.startIndex..., in: stem)) else { return (stem, "") }
        func g(_ i: Int) -> String { Range(m.range(at: i), in: stem).map { String(stem[$0]) } ?? "" }
        return ("\(g(3))-\(g(4))" + (g(5).isEmpty ? "" : "_" + g(5)), g(1))
    }
}
struct Job: Decodable, Equatable, Identifiable {
    var batch: String?
    var id: String; var vid: String?; var kind: String; var status: String; var progress: Double; var msg: String
    var err_kind: String?; var src: String?
    var created: Double; var started: Double?; var ended: Double?; var title: String
    var live: Bool { status == "queued" || status == "running" }
}
struct KeyInfo: Decodable, Equatable { var ok: Bool; var file: String? }
struct AppState: Decodable, Equatable {
    var summary: String?
    var version: Int; var folders: [String]; var videos: [Video]; var jobs: [Job]; var key: KeyInfo
    var parallel: Int; var contexts: [String: String]; var now: Double
    var fast: Bool?; var preset: Bool?; var heat_limit: Int?; var ask_board: Bool?      // 截取关键帧：快速模式、过热保护的暂停温度（90°C，0 = 关闭）、截取前是否弹出选项窗口（没有这一项按打开算）
    var ask_drop: Bool?; var ask_trans: Bool?       // 两个确认窗口是否打开（没有这一项时：删除确认按打开算，转写确认按关闭算）
    var components_ready: Bool?                     // 常用组件（板书识别、视频处理）是否齐全；刚启动、还在检查时没有这一项
    var replay_script: String?                      // 用户在设置里选的回放来源脚本的文件名（没选或用内置的教学网时为空）
    var replay_source: String?                      // 下载回放的来源："teaching"（教学网，默认）或 "haoxue"（好学）
}
/// 按日期查看（好学版）：某一天的一节课
struct DayLesson: Decodable, Equatable, Identifiable {
    var i: Int; var title: String; var course: String; var teacher: String; var room: String; var begin: String; var end: String
    var ended: Bool; var replay: Bool; var have: Bool; var folder: String?; var queued: Bool; var running: Bool?; var job: String?
    var id: Int { i }
    var canPick: Bool { ended && replay && !have && !queued }
    /// 标题里的日期在这一页是多余的（整页就是这一天）：只留“第 7-8 节”这样的部分
    var period: String { title.replacingOccurrences(of: #"^\d{4}-\d{1,2}-\d{1,2}[_ ]?"#, with: "", options: .regularExpression) }
}
struct DayReply: Decodable { var ok: Bool; var date: String?; var lessons: [DayLesson]?; var error: ErrVal? }
struct NeedFolder: Decodable { var i: Int; var course: String }
struct DayStartReply: Decodable { var ok: Bool?; var error: ErrVal?; var count: Int?; var need_folder: [NeedFolder]? }
struct SourceReply: Decodable { var ok: Bool?; var error: ErrVal?; var source: String?; var name: String? }
/// 设置页的“依赖组件”：每一项的状态、正在进行的安装
struct ComponentItem: Decodable, Equatable, Identifiable {
    var id: String; var title: String; var description: String; var ready: Bool; var version: String; var detail: String
    var can_install: Bool; var how: String          // how：这一项怎么装（例如通过 Homebrew）
}
struct ComponentJob: Decodable, Equatable { var status: String; var message: String; var error: String
    var active: Bool { status == "installing" } }
struct ComponentPython: Decodable, Equatable { var version: String; var path: String }
struct ComponentsState: Decodable, Equatable {
    var checking: Bool; var busy: Bool; var items: [ComponentItem]; var jobs: [String: ComponentJob]
    var python: ComponentPython; var root: String
}
/// 出错信息：有的接口给一句话，有的给 {kind, msg}
struct ErrVal: Decodable, Equatable {
    var kind = "other"; var msg = ""
    enum K: String, CodingKey { case kind, msg }
    init(kind: String = "other", msg: String) { self.kind = kind; self.msg = msg }
    init(from decoder: Decoder) throws {
        if let s = try? decoder.singleValueContainer().decode(String.self) { msg = s; return }
        let c = try decoder.container(keyedBy: K.self)
        kind = (try? c.decode(String.self, forKey: .kind)) ?? "other"
        msg = (try? c.decode(String.self, forKey: .msg)) ?? ""
    }
}
struct Reply: Decodable { var ok: Bool?; var error: ErrVal?; var canceled: Bool?; var count: Int?; var folder: String?; var have: [Bool]? }
struct Plan: Decodable {
    var board: [String]; var trans: [String]; var reuse: [String]; var skipped: Int
    var retry: [String: String]?
    var stamps: [String: String]?
    var estimate: String?
    var requested: [String] = []
    var redo = false
    enum CodingKeys: CodingKey { case board, trans, reuse, skipped, retry, stamps, estimate }
}
struct StartReply: Decodable { var ok: Bool?; var error: ErrVal?; var plan: Plan? }
struct Course: Decodable, Equatable, Identifiable { var i: Int; var label: String; var name: String; var teacher: String; var term: String; var id: Int { i } }
struct CoursesReply: Decodable { var ok: Bool; var courses: [Course]?; var error: ErrVal? }
struct Lesson: Decodable, Equatable, Identifiable { var i: Int; var title: String; var ended: Bool; var have: Bool; var queued: Bool
    var running: Bool?; var job: String?            // 在下载队列里时：是不是正在下、对应哪个任务（用来移出队列）
    var id: Int { i }
    var canPick: Bool { ended && !have && !queued } }
struct LessonsReply: Decodable { var ok: Bool; var label: String?; var folder: String?; var lessons: [Lesson]?; var error: ErrVal? }
struct PromptReply: Decodable { var ok: Bool; var context: String?; var hotwords: String? }

// MARK: 通信

struct API {
    let base: URL
    var replayToken: String = ""
    func url(_ path: String, _ query: [String: String] = [:]) -> URL {
        var c = URLComponents(url: base.appendingPathComponent(path), resolvingAgainstBaseURL: false)!
        if !query.isEmpty { c.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) } }
        return c.url!
    }
    func get<T: Decodable>(_ path: String, _ query: [String: String] = [:], timeout: Double = 240) async throws -> T {
        var r = URLRequest(url: url(path, query)); r.timeoutInterval = timeout; r.cachePolicy = .reloadIgnoringLocalCacheData
        let (data, _) = try await URLSession.shared.data(for: r)
        return try JSONDecoder().decode(T.self, from: data)
    }
    func post<T: Decodable>(_ path: String, _ body: [String: Any] = [:], timeout: Double = 660) async throws -> T {
        var r = URLRequest(url: url(path)); r.httpMethod = "POST"; r.timeoutInterval = timeout
        r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        r.setValue(replayToken, forHTTPHeaderField: "X-Notes-Replay-Token")
        r.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data, _) = try await URLSession.shared.data(for: r)
        return try JSONDecoder().decode(T.self, from: data)
    }
}

enum Page { case home, download, settings }
enum WebView { case board(String), timeline(String), transcript(String), picker(String) }
/// 正在窗口里显示的网页（看板书 / 时间轴 / 转写稿 / 框选位置）
struct WebTarget: Equatable { var title: String; var url: URL }

/// 下载页右边的状态
enum Loadable<T: Equatable>: Equatable { case idle, loading, failed(ErrVal), ready(T) }

// MARK: 界面状态

@MainActor
final class Store: ObservableObject {
    let api: API
    let toolDir: URL                                 // 工具文件夹（说明文档在它的「说明」子文件夹里）
    var onTheme: (String) -> Void = { _ in }         // 由 AppDelegate 接上：换主题时把图标也换掉

    @Published var state: AppState?
    @Published var page: Page = .home { didSet { web = nil } }
    @Published var web: WebTarget?                   // 不为空 = 窗口里正显示一个网页查看页，盖在当前页面上
    @Published var settingsTab = 0                   // 设置页左栏：0 设置，1 使用说明，2 工作原理，3 条款与开源
    @Published var selection = Set<String>()
    @Published var current: String? = UserDefaults.standard.string(forKey: "currentFolder")
    @Published var optBoard = true
    @Published var optTrans = false
    @Published var optRedo = false
    @Published private(set) var starting = false
    @Published var toast: String?
    @Published var theme = Theme.current.id          // 主题颜色，记在这台电脑的偏好设置里
    @Published var transPlan: Plan?                  // 不为空 = 正在确认语音转录
    @Published var boardPlan: Plan?                  // 不为空 = 正在确认截取关键帧的选项
    var boardOpts: [String: Any]?                    // 在确认窗口里选的选项，只用于接下来这一次提交
    @Published var promptFolder: String?             // 不为空 = 正在编辑这个文件夹的提示词和热词

    // 下载回放
    @Published var teachingLogin = false
    @Published var courses: Loadable<[Course]> = .idle
    @Published var term = "" {                      // "=学期名" / "?"（其他）/ "*"（全部）
        didSet { if oldValue != term { lessonSeq += 1; courseIndex = nil; lessons = .idle; picked = []; saveFolder = nil } }      // 换学期：回到还没选课的样子
    }
    @Published var courseIndex: Int?
    @Published var lessons: Loadable<[Lesson]> = .idle
    @Published var picked = Set<Int>()
    @Published var saveFolder: String?

    private var lastClicked: String?, pendingAdd = false, wasRunning = false
    private var dlSignature: String?, toastTask: Task<Void, Never>?, lessonSeq = 0, courseSeq = 0
    private var handledLoginJobs = Set<String>()

    private var pollTask: Task<Void, Never>?
    init(base: URL, toolDir: URL, replayToken: String = "") { api = API(base: base, replayToken: replayToken); self.toolDir = toolDir; pollTask = Task { [weak self] in await self?.poll() } }
    func shutdown() { pollTask?.cancel(); courseSeq += 1; lessonSeq += 1; daySeq += 1; teachingLogin = false; handledLoginJobs.removeAll() }
    var replayName: String { haoxue ? "好学" : "教学网" }
    func beginReplayLogin() { teachingLogin = true }
    /// 未登录（含登录失效、已退出登录）时下载页的样子：整页只有一句说明和“登录…”按钮。两种来源、两种查看方式都一样
    var loggedOut: ErrVal? { if case .failed(let e) = courses, e.kind == "login" { return e }; return nil }
    /// 登录失效或尚未登录：丢掉读过的课程和课次，退回未登录页；openLogin 为真时同时打开登录页
    func enterLoggedOut(_ e: ErrVal? = nil, openLogin: Bool = true) {
        courseSeq += 1; lessonSeq += 1; daySeq += 1
        lessons = .idle; courseIndex = nil; picked = []; saveFolder = nil; dayLessons = .idle; dayPicked = []
        let msg = e?.msg ?? ""
        courses = .failed(ErrVal(kind: "login", msg: msg.isEmpty ? "请登录\(replayName)后查看课程。" : msg))
        if openLogin { teachingLogin = true }
    }
    /// 有下载因为登录问题失败：登录状态确实没有了就退回未登录页；还在（比如教学网的会话过期）就只打开登录页
    private func loginFailedInDownload(_ msg: String) async {
        let st: ReplayAuthStatus? = try? await api.get("app/replay/auth", timeout: 15)
        if st?.logged_in == false { enterLoggedOut(ErrVal(kind: "login", msg: msg), openLogin: page == .download) }
        else if page == .download && !teachingLogin { beginReplayLogin() }
    }
    func replayLoginCompleted() {
        resetReplayState()
        Task {
            if byDate { await loadDay(refresh: true) } else { await loadCourses(refresh: true) }
        }
    }

    // MARK: 状态同步

    private func poll() async {
        var since = -1
        while !Task.isCancelled {
            do {
                let s: AppState = try await api.get("app/state", ["since": String(since)], timeout: 40)
                since = s.version; apply(s)
            } catch { try? await Task.sleep(nanoseconds: 800_000_000) }
        }
    }

    private func apply(_ s: AppState) {
        let known = Set(state?.folders ?? [])
        let ids = Set(s.videos.map(\.id)); selection = selection.intersection(ids)
        if pendingAdd, state != nil, let added = s.folders.first(where: { !known.contains($0) }) { setCurrent(added); pendingAdd = false }
        if current == nil || !s.folders.contains(current!) { current = s.folders.first }
        let running = s.jobs.contains(where: \.live)
        if wasRunning && !running, let summary = s.summary, !summary.isEmpty { show(summary) }
        wasRunning = running
        let sig = s.jobs.filter { $0.kind == "dl" }.map { $0.id + $0.status }.joined(separator: ",")
        let dlChanged = dlSignature != nil && dlSignature != sig; dlSignature = sig
        let liveJobIds = Set(s.jobs.map(\.id))
        handledLoginJobs = handledLoginJobs.intersection(liveJobIds)
        let currentSource = s.replay_source ?? "teaching"
        let newLoginFailedDl = s.jobs.filter {
            $0.kind == "dl" && $0.status == "failed" && $0.err_kind == "login"
            && ($0.src == nil || $0.src == currentSource) && !handledLoginJobs.contains($0.id)
        }
        for j in newLoginFailedDl { handledLoginJobs.insert(j.id) }
        if state != s { state = s }
        if let failed = newLoginFailedDl.first {
            Task { await loginFailedInDownload(failed.msg) }
        } else {
            if dlChanged, let c = courseIndex { Task { await selectCourse(c, quiet: true) } }         // 有一节下完或失败：课次列表跟着更新
            if dlChanged, byDate, case .ready = dayLessons { Task { await loadDay(quiet: true) } }
        }
    }

    /// 在窗口里打开一个网页查看页
    func openWeb(_ what: WebView, _ title: String) {
        let th = Theme.current.id, url: URL
        switch what {
        case .board(let id): url = api.url("", ["view": "board", "id": id, "theme": th])
        case .timeline(let id): url = api.url("", ["view": "timeline", "id": id, "theme": th])
        case .transcript(let id): url = api.url("", ["view": "trans", "id": id, "theme": th])
        case .picker(let folder): url = api.url("picker", ["folder": folder, "theme": th])
        }
        web = WebTarget(title: title, url: url)
    }
    /// 读「说明」文件夹里的一篇文档；没有这个文件就给一句提示
    func document(_ name: String) -> String {
        let f = toolDir.appendingPathComponent("说明").appendingPathComponent(name + ".md")
        let text = (try? String(contentsOf: f, encoding: .utf8)) ?? "# \(name)\n\n尚无此文档。将内容写入工具文件夹中的 `说明/\(name).md`，重新打开本页即可显示。"
        guard name == "使用条款与开源说明",
              let license = try? String(contentsOf: toolDir.deletingLastPathComponent().appendingPathComponent("LICENSE"), encoding: .utf8) else { return text }
        // DocView 会合并段内换行。先保留英文单词之间的空格。
        let paragraphs = license.components(separatedBy: "\n\n").map { $0.replacingOccurrences(of: "\n", with: " ") }
        return text + "\n\n## " + paragraphs.joined(separator: "\n\n")
    }
    // MARK: 下载来源（教学网 / 好学）
    var haoxue: Bool { state?.replay_source == "haoxue" }
    /// 不公开的切换方式：在设置页依次点主题颜色的第 1、4、6、5、2、3 个。点完后主题恢复成点之前的样子。
    static let sourceSecret = [1, 4, 6, 5, 2, 3]
    private var themeTaps: [(index: Int, before: String)] = []
    private func resetReplayState(login: Bool = false) {
        teachingLogin = login; courseSeq += 1; lessonSeq += 1; daySeq += 1
        courses = .idle; lessons = .idle; courseIndex = nil; picked = []; saveFolder = nil
        dayLessons = .idle; dayPicked = []; handledLoginJobs.removeAll()
    }

    func tapTheme(_ id: String) {
        let before = theme
        setTheme(id)
        guard let k = Theme.all.firstIndex(where: { $0.id == id }) else { return }
        themeTaps.append((k + 1, before))
        if themeTaps.count > Store.sourceSecret.count { themeTaps.removeFirst(themeTaps.count - Store.sourceSecret.count) }
        guard themeTaps.map(\.index) == Store.sourceSecret else { return }
        let original = themeTaps[0].before
        themeTaps = []
        setTheme(original)
        Task {
            let r: SourceReply? = try? await api.post("app/replay/source")
            guard r?.ok == true, let name = r?.name else { show(r?.error?.msg ?? "切换未成功"); return }
            state?.replay_source = r?.source
            resetReplayState()
            show("已切换为通过\(name)下载回放")
            if page == .download {
                if r?.source == "haoxue" && replayByDate { await loadDay() } else { await loadCourses(refresh: true) }
            }
        }
    }

    func setTheme(_ id: String) {
        guard let th = Theme.all.first(where: { $0.id == id }) else { return }
        Theme.current = th; UserDefaults.standard.set(id, forKey: "theme"); theme = id; onTheme(id)
    }
    // MARK: 按日期查看（好学版）
    /// 课表按北京时间：日期、星期都用这份日历算，不用本机时区。一周从周一开始。
    static let beijing: Calendar = {
        var c = Calendar(identifier: .gregorian); c.timeZone = TimeZone(identifier: "Asia/Shanghai") ?? .current; c.firstWeekday = 2
        return c
    }()
    static func dayString(_ d: Date) -> String {
        let p = beijing.dateComponents([.year, .month, .day], from: d)
        return String(format: "%04d-%02d-%02d", p.year ?? 0, p.month ?? 0, p.day ?? 0)
    }
    static func dayDate(_ s: String) -> Date? {
        let p = s.split(separator: "-").compactMap { Int($0) }
        guard p.count == 3 else { return nil }
        return beijing.date(from: DateComponents(year: p[0], month: p[1], day: p[2], hour: 12))
    }
    @Published var replayByDate = UserDefaults.standard.bool(forKey: "replayByDate") { didSet { UserDefaults.standard.set(replayByDate, forKey: "replayByDate") } }
    @Published var dayDate = Store.dayString(Date())                  // 选中的日期
    @Published var dayMonth = String(Store.dayString(Date()).prefix(7))       // 日历正在显示的月份
    @Published var dayLessons: Loadable<[DayLesson]> = .idle
    @Published var dayPicked: Set<Int> = []
    private var daySeq = 0
    var byDate: Bool { haoxue && replayByDate }
    /// 点了日历上的一天：选中它；它不在当前显示的月份里（前后一周的日子）就把日历翻到它所在的月
    func selectDay(_ d: String) {
        if d == dayDate, case .ready = dayLessons { return }
        dayDate = d; dayMonth = String(d.prefix(7)); dayPicked = []
        Task { await loadDay() }
    }
    func loadDay(refresh: Bool = false, quiet: Bool = false) async {
        daySeq += 1; let seq = daySeq
        if !quiet { dayLessons = .loading }
        let r: DayReply? = try? await api.get("app/replay/day", ["date": dayDate, "refresh": refresh ? "1" : "0"])
        guard seq == daySeq else { return }
        guard let r = r else { if !quiet { dayLessons = .failed(ErrVal(msg: "无法连接后台程序，程序可能已退出。")) }; return }
        guard r.ok, let ls = r.lessons else {
            if r.error?.kind == "login" { enterLoggedOut(r.error) }
            else if !quiet { dayLessons = .failed(r.error ?? ErrVal(msg: "发生错误")) }
            return
        }
        dayLessons = .ready(ls); dayPicked = dayPicked.intersection(Set(ls.filter(\.canPick).map(\.i)))
    }
    /// 开始下载勾选的课次。哪门课还不知道存到哪，就先逐门问一次（之后记住）
    func startDay() async {
        for _ in 0..<6 {
            let r: DayStartReply? = try? await api.post("app/replay/day/start", ["date": dayDate, "lessons": Array(dayPicked)])
            if let need = r?.need_folder, !need.isEmpty {
                for n in need {
                    guard let p = pickPath(folder: true, message: "选择「\(n.course)」回放的保存位置") else { return }
                    let x: Reply? = try? await api.post("app/replay/day/folder", ["date": dayDate, "i": n.i, "path": p])
                    if x?.ok != true { show(x?.error?.msg ?? "操作失败"); return }
                }
                continue
            }
            guard r?.ok == true else {
                if r?.error?.kind == "login" { enterLoggedOut(r?.error) }
                else { show(r?.error?.msg ?? "无法连接后台程序") }
                return
            }
            let n = r?.count ?? 0
            dayPicked = []
            show(n == 0 ? "所选课次均已在队列中或已下载" : "已加入下载队列：\(n) 节，将依次下载")
            await loadDay(quiet: true)
            return
        }
    }

    // MARK: 依赖组件
    @Published var components: ComponentsState?
    @discardableResult func loadComponents() async -> ComponentsState? {
        let c: ComponentsState? = try? await api.get("app/components", timeout: 10)
        if let c, c != components { components = c }
        return c
    }
    func installComponents(_ groups: [String]) {
        Task {
            let r: Reply? = try? await api.post("app/components/install", ["groups": groups])
            if r?.ok != true { show(r?.error?.msg ?? "无法连接后台程序") }
            await loadComponents()
        }
    }
    func cancelComponent(_ id: String) { Task { let _: Reply? = try? await api.post("app/components/cancel", ["group": id]); await loadComponents() } }
    // 只有独立版的设置按钮接入 Sparkle。本地扫描和轮询不会触发联网。
    var checkForUpdate: (() -> Void)?
    @Published var updateStatus: String?
    private var updateResult: String?
    var refreshHint: String { checkForUpdate == nil ? "刷新视频列表和依赖组件" : "刷新并检查更新" }
    func finishUpdate(_ result: String? = nil) {
        updateStatus = nil
        if refreshing { updateResult = result }
        else if let result { show(result) }
    }
    @Published private(set) var refreshing = false
    func refreshSettings() async {
        guard !refreshing, updateStatus == nil else { return }
        refreshing = true
        defer { refreshing = false }
        updateResult = nil
        checkForUpdate?()
        await refreshLocal()
    }
    private func refreshLocal() async {
        let check: Reply? = try? await api.post("app/components/refresh", timeout: 30)
        let scan: Reply? = try? await api.post("app/rescan", timeout: 60)
        var status = await loadComponents()
        for _ in 0..<60 {
            guard status?.checking == true else { break }
            try? await Task.sleep(nanoseconds: 1_000_000_000)
            status = await loadComponents()
        }
        var messages = [String]()
        if scan?.ok != true { messages.append("视频列表刷新失败") }
        if check?.ok != true || status == nil { messages.append("组件检查失败") }
        else if status?.busy == true { messages.append("组件正在安装，请稍后刷新") }
        else if status?.checking == true { messages.append("组件仍在检查中") }
        if let updateResult { messages.append(updateResult) }
        if !messages.isEmpty { show(messages.joined(separator: "，")) }
        else if updateStatus == nil { show("已刷新视频列表和依赖组件") }
    }

    func show(_ text: String) {
        toastTask?.cancel(); toast = text
        toastTask = Task { try? await Task.sleep(nanoseconds: 3_200_000_000); if !Task.isCancelled { toast = nil } }
    }

    // MARK: 读状态用的小工具

    var folders: [String] { state?.folders ?? [] }
    var jobs: [Job] { state?.jobs ?? [] }
    func videos(in folder: String?) -> [Video] { (state?.videos ?? []).filter { $0.folder == folder }.reversed() }     // 最新的在最上面
    func video(_ id: String) -> Video? { state?.videos.first { $0.id == id } }
    func jobs(of id: String) -> [Job] { jobs.filter { $0.vid == id } }
    func lastJob(_ id: String, _ kind: String) -> Job? { jobs.last { $0.vid == id && $0.kind == kind } }
    func failed(_ v: Video) -> Bool { ["board", "trans"].contains { lastJob(v.id, $0)?.status == "failed" } }
    /// 文件夹显示的名字：有重名时带上上一级
    func name(of folder: String) -> String {
        let parts = folder.split(separator: "/").map(String.init)
        let dup = folders.filter { ($0 as NSString).lastPathComponent == (folder as NSString).lastPathComponent }.count > 1
        return dup && parts.count > 1 ? parts.suffix(2).joined(separator: " / ") : (parts.last ?? folder)
    }
    func setCurrent(_ f: String) { current = f; lastClicked = nil; UserDefaults.standard.set(f, forKey: "currentFolder") }

    // MARK: 主页的操作

    func toggle(_ id: String) {
        let ids = videos(in: current).map(\.id)
        if NSEvent.modifierFlags.contains(.shift), let last = lastClicked, let a = ids.firstIndex(of: last), let b = ids.firstIndex(of: id) {
            let on = selection.contains(last)                                 // 按住 Shift 连选
            for x in ids[min(a, b)...max(a, b)] { if on { selection.insert(x) } else { selection.remove(x) } }
        } else if selection.contains(id) { selection.remove(id) } else { selection.insert(id) }
        lastClicked = id
    }
    func toggleAll() {
        let ids = videos(in: current).map(\.id)
        if ids.allSatisfy(selection.contains) { selection.subtract(ids) } else { selection.formUnion(ids) }
    }
    func confirm(_ title: String, _ text: String, _ ok: String) -> Bool {
        let a = NSAlert(); a.messageText = title; a.informativeText = text
        a.addButton(withTitle: ok); a.addButton(withTitle: "取消")
        return a.runModal() == .alertFirstButtonReturn
    }
    func pickPath(folder: Bool, message: String) -> String? {
        let p = NSOpenPanel(); p.canChooseDirectories = folder; p.canChooseFiles = !folder; p.canCreateDirectories = folder
        p.allowsMultipleSelection = false; p.prompt = "选择"; p.message = message
        return p.runModal() == .OK ? p.url?.path : nil
    }
    func send(_ path: String, _ body: [String: Any] = [:]) {
        Task {
            let r: Reply? = try? await api.post(path, body)
            if let e = r?.error { show(e.msg) }
        }
    }
    func addFolder() {
        guard let p = pickPath(folder: true, message: "选择存放课程录像的文件夹") else { return }
        addPath(p)
    }
    func addPath(_ p: String) {
        pendingAdd = true
        Task {
            let r: Reply? = try? await api.post("app/add", ["path": p])
            if let e = r?.error { pendingAdd = false; show(e.msg) }
        }
    }
    func removeFolder(_ f: String) {
        guard confirm("移除文件夹", "将「\(name(of: f))」从列表中移除？\n\n文件夹中的视频和已有的处理结果不会被删除，之后可重新添加。", "移除") else { return }
        Task { let r: Reply? = try? await api.post("app/remove", ["folder": f]); if let e = r?.error { show(e.msg) } }
    }
    func cancelAll() {
        guard confirm("全部取消", "停止全部进行中和排队中的任务？\n\n已提交至云端的语音转录不会退还额度。", "全部取消") else { return }
        send("app/cancel"); show("已取消")
    }

    /// 点「开始」：先问后台要做哪些，再按需要确认
    func startTapped() async {
        guard !starting else { return }
        starting = true
        defer { starting = false }
        let ids = Array(selection)
        let redo = optRedo, board = optBoard, trans = optTrans
        guard board || trans else { return }
        let body: [String: Any] = ["videos": ids, "board": board, "trans": trans, "redo": redo]
        guard var p: Plan = try? await api.post("app/plan", body) else { show("无法连接后台程序"); return }
        guard Set(ids) == selection, redo == optRedo, board == optBoard, trans == optTrans else {
            show("所选视频或处理方式已更改，请重新开始。"); return
        }
        p.requested = ids; p.redo = redo
        if p.board.isEmpty && p.trans.isEmpty && p.reuse.isEmpty {
            show("所选视频均已处理完成。如需重截，请勾选「重截关键帧」。"); return
        }
        if optRedo, p.board.contains(where: { video($0)?.board.done == true }),
           !confirm("重截关键帧", "将重截所选视频的关键帧，原有结果改名为「…_旧版_日期」保留。\n\n新截图的序号和时间可能变化，原有图片链接可能失效。", "重截") { return }
        boardOpts = nil
        if !p.board.isEmpty, state?.ask_board != false { boardPlan = p; return }               // 先在窗口里确认这一次截取的选项
        await continueStart(p)
    }
    /// 截取选项确认之后（或不需要确认时）按需确认转写，然后提交
    func continueStart(_ p: Plan) async {
        if !p.trans.isEmpty {
            if state?.key.ok != true { show("请先在设置中选择有效的转写密钥文件。"); return }
            if state?.ask_trans != true && p.retry == nil { await start(plan: p, contexts: [:]); return }
            transPlan = p; return                                              // 转写要花钱：在确认窗口里点了才提交
        }
        await start(plan: p, contexts: nil)
    }
    func start(plan p: Plan, contexts: [String: String]?) async {
        let planned: [String: Any] = ["board": p.board, "trans": p.trans, "reuse": p.reuse, "stamps": p.stamps ?? [:]]
        var body: [String: Any] = ["videos": p.requested, "board": !p.board.isEmpty, "trans": !p.trans.isEmpty || !p.reuse.isEmpty,
                                   "redo": p.redo, "planned": planned]
        if let retry = p.retry { body["retry"] = retry }
        if let c = contexts { body["confirm_trans"] = true; body["context_folder"] = c }
        if let o = boardOpts { body["board_opts"] = o }; boardOpts = nil
        let r: StartReply? = try? await api.post("app/start", body)
        if let e = r?.error { show(e.msg); return }
        guard let done = r?.plan else { show("启动失败"); return }
        selection.subtract(p.requested); optRedo = false
        let actions = [done.board.isEmpty ? "" : "截取关键帧 \(done.board.count) 个",
                       done.trans.isEmpty ? "" : "语音转录 \(done.trans.count) 个",
                       done.reuse.isEmpty ? "" : "恢复转写稿 \(done.reuse.count) 个"]
        show("已开始" + actions.filter { !$0.isEmpty }.joined(separator: "，") + (p.skipped > 0 ? "（跳过 \(p.skipped) 项）" : ""))
    }

    // MARK: 下载回放

    private func termKey(_ t: String) -> [Int] {
        var out = [Int](), cur = ""
        for ch in t { if ch.isNumber { cur.append(ch) } else if !cur.isEmpty { out.append(Int(cur) ?? 0); cur = "" } }
        if !cur.isEmpty { out.append(Int(cur) ?? 0) }
        return out
    }
    /// 学期选项：按名字里的数字从新到旧（26-27学年第1学期 在 25-26学年第2学期 前面），然后是“其他”“全部学期”
    var termOptions: [String] {
        guard case .ready(let cs) = courses else { return [] }
        let names = Set(cs.map(\.term).filter { !$0.isEmpty }).sorted { a, b in
            let x = termKey(a), y = termKey(b)
            return x == y ? a > b : x.lexicographicallyPrecedes(y) == false
        }
        guard !names.isEmpty else { return [] }
        return names.map { "=" + $0 } + (cs.contains { $0.term.isEmpty } ? ["?"] : []) + ["*"]
    }
    func termName(_ v: String) -> String { v == "*" ? "全部学期" : v == "?" ? "其他" : String(v.dropFirst()) }
    var shownCourses: [Course] {
        guard case .ready(let cs) = courses else { return [] }
        if termOptions.isEmpty || term == "*" { return cs }
        return cs.filter { term == "?" ? $0.term.isEmpty : "=" + $0.term == term }
    }
    /// 下载队列：正在下的在前，排队的按加入的先后
    var downloadQueue: [Job] { jobs.filter { $0.kind == "dl" && $0.live }.sorted { ($0.status == "running" ? 0 : 1, $0.created) < ($1.status == "running" ? 0 : 1, $1.created) } }
    var course: Course? { if case .ready(let cs) = courses, let i = courseIndex { return cs.first { $0.i == i } }; return nil }

    func loadCourses(refresh: Bool = false) async {
        courseSeq += 1; lessonSeq += 1; let my = courseSeq
        let hadList: Bool = { if case .ready = courses { return true }; return false }()
        if !hadList { courses = .loading }
        coursesBusy = true; defer { coursesBusy = false }
        let r: CoursesReply? = try? await api.get("app/replay/courses", refresh ? ["refresh": "1"] : [:])
        guard my == courseSeq else { return }
        courseIndex = nil; lessons = .idle; picked = []; saveFolder = nil
        guard let r = r else { courses = .failed(ErrVal(msg: "无法连接后台程序，程序可能已退出。")); return }
        guard r.ok, let cs = r.courses else {
            if r.error?.kind == "login" { enterLoggedOut(r.error) } else { courses = .failed(r.error ?? ErrVal(msg: "发生错误")) }
            return
        }
        courses = .ready(cs)
        if !termOptions.contains(term) { term = termOptions.first ?? "*" }            // 默认最近的学期
    }
    @Published var coursesBusy = false

    func selectCourse(_ i: Int, refresh: Bool = false, quiet: Bool = false) async {
        lessonSeq += 1; let my = lessonSeq, same = courseIndex == i
        courseIndex = i
        if !quiet { lessons = .loading }
        var q = ["c": String(i)]; if refresh { q["refresh"] = "1" }
        let r: LessonsReply? = try? await api.get("app/replay/lessons", q)
        guard my == lessonSeq, courseIndex == i else { return }
        guard let r = r, r.ok, let ls = r.lessons else {
            if r?.error?.kind == "login" { enterLoggedOut(r?.error) }
            else if !quiet { lessons = .failed(r?.error ?? ErrVal(msg: "无法连接后台程序，程序可能已退出。")) }
            return
        }
        let old = quiet && same ? picked : nil                                       // 悄悄重读时不动已经勾好的
        picked = Set(ls.filter { $0.canPick && (old == nil || old!.contains($0.i)) }.map(\.i))
        saveFolder = r.folder; lessons = .ready(ls)
    }
    func chooseSaveFolder() {
        guard let c = courseIndex, let p = pickPath(folder: true, message: "选择该课程回放的保存位置") else { return }
        let seq = lessonSeq
        Task {
            let r: Reply? = try? await api.post("app/replay/folder", ["c": c, "path": p])
            guard c == courseIndex else { return }
            if seq != lessonSeq { await selectCourse(c, quiet: true); return }
            guard let r = r, r.ok == true, let have = r.have, case .ready(var ls) = lessons else { show(r?.error?.msg ?? "操作失败"); return }
            for k in ls.indices where k < have.count { ls[k].have = have[k] }
            saveFolder = r.folder; lessons = .ready(ls); picked.formIntersection(ls.filter(\.canPick).map(\.i))
        }
    }
    func startDownload() async {
        guard let c = courseIndex else { return }
        let r: Reply? = try? await api.post("app/replay/start", ["c": c, "lessons": picked.sorted()])          // 按课次先后排进队列
        guard let r = r, r.ok == true else {
            if r?.error?.kind == "login" { enterLoggedOut(r?.error) }
            else { show(r?.error?.msg ?? "操作失败") }
            return
        }
        picked = []
        let n = r.count ?? 0, busy = jobs.contains { $0.kind == "dl" && $0.live }
        show(n == 0 ? "所选课次均已在队列中或已下载" : busy ? "已加入下载队列：\(n) 节，将依次下载" : "已开始下载 \(n) 节，完成后将显示在主页中")
        await selectCourse(c, quiet: true)                    // 马上把这几节标成“排队中”
    }
    func logoutTeaching() {
        Task {
            let reply: Reply? = try? await api.post("app/replay/logout")
            if reply?.ok == true {
                resetReplayState(); enterLoggedOut()            // 退回未登录页并打开登录页；在登录页点“返回”看到的是未登录页
            } else { show(reply?.error?.msg ?? "退出登录失败，请重试。") }
        }
    }

    // MARK: 设置

    /// 设置页“回放来源”：选一个脚本文件来换来源；clear 为恢复内置的教学网
    func chooseReplayScript(clear: Bool = false) {
        var body: [String: Any] = ["clear": true]
        if !clear {
            guard let p = pickPath(folder: false, message: "选择回放来源脚本") else { return }
            body = ["path": p]
        }
        Task {
            let r: SourceReply? = try? await api.post("app/replay/script", body)
            guard r?.ok == true, let name = r?.name else { show(r?.error?.msg ?? "切换未成功"); return }
            state?.replay_source = r?.source
            resetReplayState()
            show("已切换为通过\(name)下载回放")
        }
    }
    func chooseKeyFile() {
        guard let p = pickPath(folder: false, message: "选择从百炼控制台下载的 CSV 密钥文件") else { return }
        Task { let r: Reply? = try? await api.post("app/keyfile", ["path": p]); show(r?.ok == true ? "已设置" : (r?.error?.msg ?? "操作失败")) }
    }
}
