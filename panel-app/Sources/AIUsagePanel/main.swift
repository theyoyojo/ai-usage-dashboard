import AppKit
import Carbon
import PanelKit
import PanelKitMac
import WebKit

let port = ProcessInfo.processInfo.environment["AIU_PORT"] ?? "8787"
let baseURL = URL(string: "http://127.0.0.1:\(port)/")!
let panelURL = URL(string: "http://127.0.0.1:\(port)/?panel=1")!
let aiuPath = NSString(string: "~/ai-usage-dashboard/aiu").expandingTildeInPath
let logPath = NSString(string: "~/ai-usage-dashboard/logs/server.log").expandingTildeInPath
let frameKey = "panelFrame"

/// A strip at the top of the borderless panel that drags the window.
final class DragStrip: NSView {
    override var mouseDownCanMoveWindow: Bool { true }
    override func mouseDown(with event: NSEvent) { window?.performDrag(with: event) }
    override func draw(_ dirtyRect: NSRect) {
        NSColor.tertiaryLabelColor.setFill()
        NSBezierPath(roundedRect: NSRect(x: bounds.midX - 18, y: bounds.midY - 2, width: 36, height: 4), xRadius: 2, yRadius: 2).fill()
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKUIDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    let placement = PanelPlacement(defaultWidth: 460, defaultHeight: 700, minimumWidth: 340, minimumHeight: 360)
    let hotKey = HotKey(id: 1, signature: OSType(0x4149_5553)) // 'AIUS'
    var panel: SearchPanel!
    var web: WKWebView!
    var statusItem: NSStatusItem!
    var server: Process?
    var modalOpen = false
    var loaded = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildPanel()
        buildStatusItem()
        hotKey.action = { [weak self] in self?.toggle() }
        let status = hotKey.register(keyCode: UInt32(kVK_ANSI_U), modifiers: UInt32(controlKey | optionKey))
        if status != noErr { NSLog("AI Usage: could not register ⌃⌥U (\(status))") }
        Task {
            await ensureServer()
            if CommandLine.arguments.contains("--snapshot") { show() } else { load() }
            refreshBadge()
        }
        Timer.scheduledTimer(withTimeInterval: 120, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refreshBadge() }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        server?.terminate()
    }

    // MARK: server

    nonisolated func reachable() async -> Bool {
        var request = URLRequest(url: baseURL.appendingPathComponent("api/state"), timeoutInterval: 2)
        request.httpMethod = "HEAD"
        // The server only answers GET; any HTTP answer at all means it is up.
        guard let (_, response) = try? await URLSession.shared.data(for: request) else { return false }
        return response is HTTPURLResponse
    }

    /// Starts `aiu serve` as a child when nothing answers on the port (a LaunchAgent or a shell may already run it).
    func ensureServer() async {
        if await reachable() { return }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: aiuPath)
        process.arguments = ["serve", "--port", port]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + NSString(string: "~/.local/bin").expandingTildeInPath
        env["USER"] = env["USER"] ?? NSUserName()
        process.environment = env
        FileManager.default.createFile(atPath: logPath, contents: nil)
        if let log = FileHandle(forWritingAtPath: logPath) {
            log.seekToEndOfFile()
            process.standardOutput = log
            process.standardError = log
        }
        do { try process.run(); server = process } catch { NSLog("AI Usage: could not start the server: \(error)") }
        for _ in 0..<40 where !(await reachable()) { try? await Task.sleep(nanoseconds: 250_000_000) }
    }

    // MARK: panel

    func buildPanel() {
        panel = SearchPanel.quickPanel(title: "AI Usage", placement: placement)
        panel.delegate = self
        let chrome = NSVisualEffectView()
        chrome.material = .popover
        chrome.blendingMode = .behindWindow
        chrome.state = .active
        chrome.wantsLayer = true
        chrome.layer?.cornerRadius = 14
        chrome.layer?.masksToBounds = true

        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "aiu")
        web = WKWebView(frame: .zero, configuration: config)
        web.setValue(false, forKey: "drawsBackground")
        web.uiDelegate = self
        web.navigationDelegate = self

        let strip = DragStrip()
        for view in [strip, web!] as [NSView] {
            view.translatesAutoresizingMaskIntoConstraints = false
            chrome.addSubview(view)
        }
        NSLayoutConstraint.activate([
            strip.topAnchor.constraint(equalTo: chrome.topAnchor),
            strip.leadingAnchor.constraint(equalTo: chrome.leadingAnchor),
            strip.trailingAnchor.constraint(equalTo: chrome.trailingAnchor),
            strip.heightAnchor.constraint(equalToConstant: 14),
            web.topAnchor.constraint(equalTo: strip.bottomAnchor),
            web.leadingAnchor.constraint(equalTo: chrome.leadingAnchor),
            web.trailingAnchor.constraint(equalTo: chrome.trailingAnchor),
            web.bottomAnchor.constraint(equalTo: chrome.bottomAnchor),
        ])
        panel.contentView = chrome
        panel.handleKey = { [weak self] event in
            guard let self else { return false }
            let command = event.modifierFlags.contains(.command)
            switch (event.keyCode, command, event.charactersIgnoringModifiers) {
            case (53, _, _): self.hide(); return true                          // Esc
            case (_, true, "w"): self.hide(); return true
            case (_, true, "r"): self.web.evaluateJavaScript("load(true)"); return true
            case (_, true, "q"): NSApp.terminate(nil); return true
            default: return false
            }
        }
    }

    func load() {
        web.load(URLRequest(url: panelURL))
    }

    func toggle() {
        panel.isVisible && panel.isKeyWindow ? hide() : show()
    }

    func show() {
        let mouse = NSEvent.mouseLocation
        let screen = NSScreen.screens.first { NSMouseInRect(mouse, $0.frame, false) } ?? NSScreen.main
        if let screen {
            var saved: PanelFrame?
            if let data = UserDefaults.standard.data(forKey: frameKey) { saved = try? JSONDecoder().decode(PanelFrame.self, from: data) }
            let frame = placement.frame(saved: saved, workArea: PanelFrame(screen.visibleFrame), yAxisUp: true)
            panel.setFrame(NSRect(frame), display: true)
        }
        panel.makeKeyAndOrderFront(nil)
        if loaded { web.evaluateJavaScript("window.aiuShown && aiuShown()") } else { load() }
    }

    func hide() {
        saveFrame()
        panel.orderOut(nil)
    }

    func saveFrame() {
        if let data = try? JSONEncoder().encode(PanelFrame(panel.frame)) { UserDefaults.standard.set(data, forKey: frameKey) }
    }

    func windowDidResignKey(_ notification: Notification) {
        // Click anywhere else and the quick panel goes away, unless one of its own alerts took focus.
        if !modalOpen { hide() }
    }
    func windowDidMove(_ notification: Notification) { if panel.isVisible { saveFrame() } }
    func windowDidResize(_ notification: Notification) { if panel.isVisible { saveFrame() } }

    // MARK: menu bar

    func buildStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            button.image = NSImage(systemSymbolName: "gauge.with.dots.needle.33percent", accessibilityDescription: "AI Usage")
            button.imagePosition = .imageLeading
            button.toolTip = "AI Usage (⌃⌥U)"
            button.target = self
            button.action = #selector(statusClicked)
            button.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }
    }

    @objc func statusClicked() {
        if NSApp.currentEvent?.type == .rightMouseUp || NSApp.currentEvent?.modifierFlags.contains(.control) == true {
            let menu = NSMenu()
            menu.addItem(withTitle: "Show panel  (⌃⌥U)", action: #selector(showFromMenu), keyEquivalent: "").target = self
            menu.addItem(withTitle: "Open full dashboard", action: #selector(openFull), keyEquivalent: "").target = self
            menu.addItem(withTitle: "Refresh usage", action: #selector(refreshNow), keyEquivalent: "").target = self
            menu.addItem(.separator())
            menu.addItem(withTitle: "Quit AI Usage", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
            statusItem.menu = menu
            statusItem.button?.performClick(nil)
            statusItem.menu = nil
        } else {
            toggle()
        }
    }

    @objc func showFromMenu() { show() }
    @objc func openFull() { NSWorkspace.shared.open(baseURL) }
    @objc func refreshNow() { show(); web.evaluateJavaScript("load(true)"); refreshBadge() }

    /// The menu-bar figure: the fullest account-wide window of the Claude account Hermes is on.
    func refreshBadge() {
        Task {
            guard let (data, _) = try? await URLSession.shared.data(from: baseURL.appendingPathComponent("api/state")),
                  let state = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let accounts = state["accounts"] as? [[String: Any]] else {
                statusItem.button?.title = ""
                return
            }
            let active = accounts.filter { ($0["kind"] as? String) == "claude" && !(($0["active_in"] as? [String]) ?? []).isEmpty }
            let percents = active.flatMap { account -> [Double] in
                let windows = ((account["usage"] as? [String: Any])?["windows"] as? [[String: Any]]) ?? []
                return windows.filter { ($0["scope"] as? String) != "model" }.compactMap { $0["percent"] as? Double }
            }
            let profiles = (state["profiles"] as? [[String: Any]]) ?? []
            if profiles.contains(where: { ($0["auto"] as? Bool) == true && ($0["exhausted"] as? Bool) == true }) {
                // Every Claude account is at its limit: Hermes is on the ChatGPT fallback.
                statusItem.button?.title = " GPT"
                statusItem.button?.contentTintColor = .systemOrange
            } else if let worst = percents.max() {
                statusItem.button?.title = " \(Int(worst.rounded()))%"
                statusItem.button?.contentTintColor = worst >= 90 ? .systemRed : worst >= 70 ? .systemOrange : nil
            } else {
                statusItem.button?.title = ""
            }
        }
    }

    // MARK: web view

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        switch message.body as? String {
        case "open-full": hide(); openFull()
        case "hide": hide()
        case "changed": refreshBadge()
        default: break
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        loaded = true
        // Self-test: `AIUsagePanel --snapshot <png>` opens the panel, waits for the usage cards, writes what it shows, quits.
        let args = CommandLine.arguments
        guard let index = args.firstIndex(of: "--snapshot"), index + 1 < args.count, webView.url?.host == "127.0.0.1" else { return }
        let path = args[index + 1]
        Task {
            try? await Task.sleep(nanoseconds: 12_000_000_000)
            webView.takeSnapshot(with: nil) { image, _ in
                if let tiff = image?.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
                   let png = rep.representation(using: .png, properties: [:]) {
                    try? png.write(to: URL(fileURLWithPath: path))
                }
                print("panel frame \(self.panel.frame) visible \(self.panel.isVisible) key \(self.panel.isKeyWindow)")
                NSApp.terminate(nil)
            }
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        loaded = false
        let html = """
        <html><body style="font:13px -apple-system;color:#888;display:grid;place-items:center;height:90vh;text-align:center">
        <div>Starting the usage server…<br><small>\(error.localizedDescription)</small></div></body></html>
        """
        webView.loadHTMLString(html, baseURL: nil)
        Task { await ensureServer(); try? await Task.sleep(nanoseconds: 1_500_000_000); load() }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction, decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        if let url = action.request.url, let host = url.host, host != "127.0.0.1", host != "localhost" {
            NSWorkspace.shared.open(url)
            return decisionHandler(.cancel)
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url { NSWorkspace.shared.open(url) }
        return nil
    }

    private func runAlert(_ text: String, buttons: [String], field: NSTextField? = nil) -> NSApplication.ModalResponse {
        modalOpen = true
        defer { modalOpen = false; panel.makeKeyAndOrderFront(nil) }
        let alert = NSAlert()
        alert.messageText = text
        buttons.forEach { alert.addButton(withTitle: $0) }
        if let field { alert.accessoryView = field; alert.window.initialFirstResponder = field }
        NSApp.activate(ignoringOtherApps: true)
        return alert.runModal()
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping @MainActor () -> Void) {
        _ = runAlert(message, buttons: ["OK"]); completionHandler()
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping @MainActor (Bool) -> Void) {
        completionHandler(runAlert(message, buttons: ["OK", "Cancel"]) == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor (String?) -> Void) {
        let field = NSTextField(string: defaultText ?? "")
        field.frame = NSRect(x: 0, y: 0, width: 260, height: 24)
        completionHandler(runAlert(prompt, buttons: ["OK", "Cancel"], field: field) == .alertFirstButtonReturn ? field.stringValue : nil)
    }
}

MainActor.assumeIsolated {
    let app = NSApplication.shared
    let delegate = AppDelegate()
    app.delegate = delegate
    app.setActivationPolicy(.accessory)
    withExtendedLifetime(delegate) { app.run() }
}
