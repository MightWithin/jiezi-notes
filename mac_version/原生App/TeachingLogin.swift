import Cocoa
import SwiftUI
import WebKit

/// 两个来源使用相同的整页布局。认证页来自北大；不读取密码框。
enum ReplayLoginSource: String {
    case teaching, haoxue
    var name: String { self == .haoxue ? "好学" : "教学网" }
    var loginURL: URL {
        URL(string: self == .haoxue
            ? "https://passport.pku.edu.cn/auth/login?redirect=https://passport.pku.edu.cn/auth/app-login"
            : "https://course.pku.edu.cn/webapps/bb-sso-BBLEARN/login.html")!
    }
}

struct ReplayAuthStatus: Decodable {
    var ok: Bool?; var source: String?; var revision: Int?; var logged_in: Bool?; var updated: Double?; var error: ErrVal?
}

@MainActor
struct ReplayLoginPage: View {
    @StateObject private var model: ReplayLoginModel
    let canceled: () -> Void
    init(api: API, source: ReplayLoginSource, completed: @escaping () -> Void, canceled: @escaping () -> Void) {
        _model = StateObject(wrappedValue: ReplayLoginModel(api: api, source: source, completed: completed))
        self.canceled = canceled
    }
    var body: some View {
        VStack(spacing: 0) {
            ReplayLoginBrowser(model: model).frame(maxWidth: .infinity, maxHeight: .infinity)
            Rectangle().fill(Color.line).frame(height: 1)
            HStack(spacing: 14) {
                VStack(alignment: .leading, spacing: 5) {
                    Text("登录" + model.source.name).font(.system(size: 19, weight: .semibold)).foregroundStyle(Color.ink)
                    Text(model.source == .haoxue ? "在北大官方页面完成认证后，将自动返回课程列表。" : "请在北大官方页面完成认证，进入教学网后点击“完成登录”。")
                        .font(.system(size: 12.5)).foregroundStyle(Color.ink2)
                }
                Spacer(minLength: 12)
                if model.saving { ProgressView().controlSize(.small); Text("正在验证…").font(.system(size: 12.5)).foregroundStyle(Color.ink2) }
                Button("返回", action: canceled).buttonStyle(Pill())
                Button("重新载入") { model.start() }.buttonStyle(Pill()).disabled(model.saving)
                if model.source == .teaching {
                    Button("完成登录") { model.submitTeaching() }.buttonStyle(Pill(kind: .primary)).disabled(!model.ready || model.saving)
                }
            }.padding(.horizontal, 22).padding(.vertical, 18).background(Color.panel)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity).background(Color.bg)
        .onAppear { model.start() }
        .onDisappear { model.stop() }
        .alert("无法完成登录", isPresented: Binding(get: { model.error != nil }, set: { if !$0 { model.error = nil } })) {
            Button("重新载入") { model.start() }
            Button("返回", role: .cancel, action: canceled)
        } message: { Text(model.error ?? "请重试。") }
    }
}

@MainActor
final class ReplayLoginModel: NSObject, ObservableObject, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    let api: API
    let source: ReplayLoginSource
    let completed: () -> Void
    let web: WKWebView
    @Published var saving = false
    @Published var ready = false
    @Published var error: String?
    private var revision: Int?
    private var sequence = 0
    private var active = false
    private var finished = false
    private var requestTask: Task<Void, Never>?

    init(api: API, source: ReplayLoginSource, completed: @escaping () -> Void) {
        self.api = api; self.source = source; self.completed = completed
        let config = WKWebViewConfiguration()
        // 每次打开独立网页会话；退出登录不会被旧 WebKit Cookie 自动恢复。
        config.websiteDataStore = .nonPersistent()
        config.preferences.javaScriptCanOpenWindowsAutomatically = true
        web = WKWebView(frame: .zero, configuration: config)
        super.init()
        web.navigationDelegate = self; web.uiDelegate = self; web.allowsBackForwardNavigationGestures = true
        if source == .haoxue {
            // 官方服务器按网页标识选择回调格式；移动端分支才发送 PKULoginSuccess。
            web.customUserAgent = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
            config.userContentController.add(self, name: "PKULoginSuccess")
        }
    }
    func start() {
        sequence += 1; let current = sequence
        active = true; finished = false; ready = false; saving = false; error = nil
        requestTask?.cancel(); web.stopLoading()
        if source == .haoxue {
            web.configuration.userContentController.removeScriptMessageHandler(forName: "PKULoginSuccess")
            web.configuration.userContentController.add(self, name: "PKULoginSuccess")
        }
        requestTask = Task {
            let auth: ReplayAuthStatus? = try? await api.post("app/replay/auth/begin", ["source": source.rawValue], timeout: 15)
            guard active, current == sequence, !Task.isCancelled else { return }
            guard auth?.ok == true, let revision = auth?.revision else {
                error = auth?.error?.msg ?? "无法连接后台程序，请返回后重试。"; return
            }
            self.revision = revision
            web.load(URLRequest(url: source.loginURL))
        }
    }
    func stop() {
        guard active else { return }
        active = false; sequence += 1; requestTask?.cancel(); web.stopLoading()
        web.configuration.userContentController.removeScriptMessageHandler(forName: "PKULoginSuccess")
        if !finished, let revision {
            let api = api, source = source.rawValue
            Task { let _: Reply? = try? await api.post("app/replay/auth/cancel", ["source": source, "revision": revision], timeout: 10) }
        }
    }
    func submitTeaching() {
        guard source == .teaching, active, ready, !saving, let revision else { return }
        saving = true; let current = sequence
        web.configuration.websiteDataStore.httpCookieStore.getAllCookies { [weak self] cookies in
            Task { @MainActor [weak self] in
                guard let self, self.active, self.sequence == current else { return }
                let rows: [[String: Any]] = cookies.compactMap { cookie in
                    let host = cookie.domain.lowercased()
                    guard host == "pku.edu.cn" || host == ".pku.edu.cn" || host.hasSuffix(".pku.edu.cn") else { return nil }
                    var row: [String: Any] = ["name": cookie.name, "value": cookie.value, "domain": host, "path": cookie.path, "secure": cookie.isSecure]
                    if let date = cookie.expiresDate { row["expires"] = date.timeIntervalSince1970 }
                    return row
                }
                self.send("app/replay/session", ["cookies": rows, "revision": revision], sequence: current)
            }
        }
    }
    private func send(_ endpoint: String, _ body: [String: Any], sequence current: Int) {
        requestTask = Task {
            let reply: Reply? = try? await api.post(endpoint, body, timeout: 75)
            guard active, sequence == current, !Task.isCancelled else { return }
            saving = false
            if reply?.ok == true { finished = true; completed() }
            else { error = reply?.error?.msg ?? "无法验证登录，请检查网络后重新载入。" }
        }
    }
    static func permitted(_ url: URL, teaching: Bool) -> Bool {
        if url.absoluteString == "about:blank" { return true }
        guard url.scheme == "https", let host = url.host?.lowercased(), url.user == nil, url.password == nil,
              url.port == nil || url.port == 443 else { return false }
        return host == "pku.edu.cn" || host.hasSuffix(".pku.edu.cn") || (teaching && host == "developer.blackboard.com")
    }
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard active, let url = action.request.url else { decisionHandler(.cancel); return }
        let host = url.host?.lowercased() ?? ""
        let pku = host == "pku.edu.cn" || host.hasSuffix(".pku.edu.cn")
        if url.scheme == "http", pku, url.port == nil || url.port == 80,
           var parts = URLComponents(url: url, resolvingAgainstBaseURL: false) {
            parts.scheme = "https"; parts.port = nil
            if let secure = parts.url { var request = action.request; request.url = secure; decisionHandler(.cancel); webView.load(request); return }
        }
        if url.scheme == "javascript", let current = webView.url, Self.permitted(current, teaching: source == .teaching) { decisionHandler(.allow); return }
        guard Self.permitted(url, teaching: source == .teaching) else {
            if action.targetFrame?.isMainFrame != false && action.navigationType == .linkActivated { error = "此链接不属于北大认证站点，已停止打开。" }
            decisionHandler(.cancel); return
        }
        decisionHandler(.allow)
    }
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url, Self.permitted(url, teaching: source == .teaching) { webView.load(action.request) }
        return nil
    }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { if active { ready = true } }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError issue: Error) { navigationFailed(issue) }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError issue: Error) { navigationFailed(issue) }
    private func navigationFailed(_ issue: Error) {
        if active, (issue as NSError).code != NSURLErrorCancelled { ready = false; error = "认证页面未能载入，请检查网络后点击“重新载入”。" }
    }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { if active { ready = false; error = "登录页面意外停止，请重新载入。" } }
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard active, source == .haoxue, !saving, let revision,
              message.name == "PKULoginSuccess", message.frameInfo.isMainFrame,
              message.frameInfo.securityOrigin.protocol == "https", message.frameInfo.securityOrigin.host == "passport.pku.edu.cn",
              let url = message.frameInfo.request.url, url.host == "passport.pku.edu.cn", url.path == "/auth/app-login",
              url.port == nil || url.port == 443 else { return }
        var payload = message.body as? [String: Any]
        if payload == nil, let text = message.body as? String, let data = text.data(using: .utf8) { payload = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] }
        guard let token = payload?["_token"] as? String, !token.isEmpty, let cookie = payload?["_cookieToken"] as? String, !cookie.isEmpty else {
            error = "官方登录回调未包含完整登录信息，请重新载入。"; return
        }
        saving = true
        send("app/replay/haoxue-session", ["tokens": ["_token": token, "_cookieToken": cookie], "revision": revision], sequence: sequence)
    }
}

private struct ReplayLoginBrowser: NSViewRepresentable {
    let model: ReplayLoginModel
    func makeNSView(context: Context) -> WKWebView { model.web }
    func updateNSView(_ view: WKWebView, context: Context) {}
}

/// 网页入口使用相同的整页原生组件。
@MainActor
final class TeachingLoginDelegate: NSObject, NSApplicationDelegate {
    private var window: NSWindow?
    let api: API; let clearOnly: Bool; let source: ReplayLoginSource
    init(api: API, clearOnly: Bool = false, source: ReplayLoginSource = .teaching) { self.api = api; self.clearOnly = clearOnly; self.source = source }
    func applicationDidFinishLaunching(_ notification: Notification) {
        if clearOnly { NSApp.terminate(nil); return }
        let menu = NSMenu(); let appItem = NSMenuItem(); menu.addItem(appItem)
        let appMenu = NSMenu(); appMenu.addItem(withTitle: "退出登录页", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"); appItem.submenu = appMenu
        let editItem = NSMenuItem(); menu.addItem(editItem); let edit = NSMenu(title: "编辑")
        edit.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit; NSApp.mainMenu = menu
        let panel = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 760), styleMask: [.titled,.closable,.resizable], backing: .buffered, defer: false)
        panel.title = "芥子听课 · 登录" + source.name; panel.minSize = NSSize(width: 900, height: 620)
        panel.contentView = NSHostingView(rootView: ReplayLoginPage(api: api, source: source, completed: { NSApp.terminate(nil) }, canceled: { NSApp.terminate(nil) }))
        panel.isReleasedWhenClosed = false; window = panel; panel.center(); panel.makeKeyAndOrderFront(nil); NSApp.activate(ignoringOtherApps: true)
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}
