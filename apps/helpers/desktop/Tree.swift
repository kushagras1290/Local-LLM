// A bounded, pruned view of one window's accessibility tree (B18). The walk is written against
// `UINode`, so the same pruning, secure-field and revision rules run on a live application and
// on a recorded fixture.

import CryptoKit
import Foundation

struct NodeFacts {
    var role = ""
    var subrole = ""
    var title = ""
    var description = ""
    var identifier = ""
    var placeholder = ""
    var enabled = true
    var focused = false
    var frame: CGRect?
}

enum ActionOutcome {
    case done
    /// The application rejected the request before doing anything.
    case refused(String)
    /// The request left this process, and whether the application acted on it is not known.
    case uncertain(String)
}

@MainActor
protocol UINode: AnyObject {
    /// Everything except the value, so a secure field's content is never requested.
    func facts() -> NodeFacts
    func value(maxLength: Int) -> String?
    func children(limit: Int) -> (nodes: [any UINode], more: Bool)
    func actions() -> [String]
    func valueSettable() -> Bool
    func press() -> ActionOutcome
    func setValue(_ text: String) -> ActionOutcome
}

struct WalkLimits {
    var maxDepth = 40
    var maxNodes = 4000
    var maxElements = 400
    var maxText = 200
    var maxChildren = 300
    var deadline = Date.distantFuture

    init(_ request: Request) throws {
        maxDepth = try request.int("max_depth", default: maxDepth, in: 1...100)
        maxNodes = try request.int("max_nodes", default: maxNodes, in: 1...20000)
        maxElements = try request.int("max_elements", default: maxElements, in: 1...2000)
        maxText = try request.int("max_text", default: maxText, in: 1...4000)
        maxChildren = try request.int("max_children", default: maxChildren, in: 1...2000)
        let budget = try request.int("deadline_ms", default: 8000, in: 100...60000)
        deadline = Date().addingTimeInterval(Double(budget) / 1000)
    }
}

struct Element {
    let path: String
    let depth: Int
    let facts: NodeFacts
    let value: String?
    let secure: Bool
    let actions: [String]
    let settable: Bool
    let fingerprint: String
    let chain: String
    let node: any UINode

    func json() -> [String: Any] {
        var body: [String: Any] = [
            "path": path,
            "depth": depth,
            "role": facts.role,
            "enabled": facts.enabled,
            "focused": facts.focused,
            "secure": secure,
            "actions": actions,
            "settable": settable,
            "fingerprint": fingerprint,
            "chain": chain,
        ]
        for (key, text) in [
            ("subrole", facts.subrole), ("title", facts.title),
            ("description", facts.description), ("identifier", facts.identifier),
            ("placeholder", facts.placeholder),
        ] where !text.isEmpty {
            body[key] = text
        }
        if let value {
            body["value"] = value
        }
        if let frame = facts.frame {
            body["frame"] = rectangle(frame)
        }
        return body
    }
}

let secureRole = "AXSecureTextField"
let textRoles: Set<String> = ["AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"]
let interactiveRoles: Set<String> = [
    "AXButton", "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton", "AXComboBox",
    "AXTextField", "AXTextArea", "AXSearchField", "AXSlider", "AXLink", "AXIncrementor",
    "AXDisclosureTriangle", "AXMenuItem", "AXMenuBarItem", "AXColorWell", "AXSwitch", "AXToggle",
    "AXStepper", "AXSegmentedControl", "AXTab",
]
/// Roles whose value is layout state, not content: reading it costs a round trip and says nothing.
let containerRoles: Set<String> = [
    "AXApplication", "AXWindow", "AXSheet", "AXDrawer", "AXGroup", "AXScrollArea", "AXSplitGroup",
    "AXSplitter", "AXScrollBar", "AXTable", "AXOutline", "AXList", "AXRow", "AXColumn",
    "AXToolbar", "AXTabGroup", "AXMenuBar", "AXMenu", "AXLayoutArea", "AXBrowser", "AXWebArea",
    "AXImage", "AXUnknown", "AXGrowArea", "AXMatte", "AXRuler", "AXRadioGroup",
]

func isSecure(_ facts: NodeFacts) -> Bool {
    facts.role == secureRole || facts.subrole == secureRole
}

func digest(_ parts: [String]) -> String {
    var hasher = SHA256()
    for part in parts {
        hasher.update(data: Data(part.utf8))
        hasher.update(data: Data([0x1f]))
    }
    return hasher.finalize().prefix(12).map { String(format: "%02x", $0) }.joined()
}

func fingerprint(_ facts: NodeFacts) -> String {
    digest([facts.role, facts.subrole, facts.title, facts.description, facts.identifier])
}

func clipped(_ text: String, _ limit: Int) -> String {
    text.count <= limit ? text : String(text.prefix(limit))
}

@MainActor
final class Walker {
    private let limits: WalkLimits
    private var hasher = SHA256()
    private(set) var elements: [Element] = []
    private(set) var visited = 0
    private(set) var truncated = false
    private(set) var timedOut = false
    private var stopped = false

    init(limits: WalkLimits) {
        self.limits = limits
    }

    /// Walks the children of `root`. The root itself (a window or menu bar) is identified by the
    /// caller and is not an element.
    func run(root: any UINode, rootFacts: NodeFacts) -> String {
        record(path: "", facts: rootFacts, text: "")
        descend(root, path: "", depth: 0, chain: digest([fingerprint(rootFacts)]))
        return hasher.finalize().prefix(16).map { String(format: "%02x", $0) }.joined()
    }

    func json(revision: String) -> [String: Any] {
        [
            "revision": revision,
            "elements": elements.map { $0.json() },
            "visited": visited,
            "truncated": truncated,
            "timed_out": timedOut,
        ]
    }

    private func record(path: String, facts: NodeFacts, text: String) {
        let fields = [
            path, facts.role, facts.subrole, facts.title, facts.description, facts.identifier,
            facts.enabled ? "1" : "0", text,
        ]
        for field in fields {
            hasher.update(data: Data(field.utf8))
            hasher.update(data: Data([0x1f]))
        }
        hasher.update(data: Data([0x1e]))
    }

    private func descend(_ node: any UINode, path: String, depth: Int, chain: String) {
        guard depth < limits.maxDepth else {
            truncated = true
            return
        }
        let (children, more) = node.children(limit: limits.maxChildren)
        if more {
            truncated = true
        }
        for (index, child) in children.enumerated() {
            let childPath = path.isEmpty ? String(index) : "\(path).\(index)"
            visit(child, path: childPath, depth: depth + 1, chain: chain)
            if stopped {
                return
            }
        }
    }

    private func visit(_ node: any UINode, path: String, depth: Int, chain: String) {
        if visited >= limits.maxNodes || Date() > limits.deadline {
            timedOut = visited < limits.maxNodes
            truncated = true
            stopped = true
            return
        }
        visited += 1
        var facts = node.facts()
        facts.title = clipped(facts.title, limits.maxText)
        facts.description = clipped(facts.description, limits.maxText)
        facts.placeholder = clipped(facts.placeholder, limits.maxText)
        let secure = isSecure(facts)
        var value: String?
        if !secure && !containerRoles.contains(facts.role) {
            value = node.value(maxLength: limits.maxText)
        }
        // Static text is part of what an element means ("Delete" next to which name); the content
        // of editable fields and indicators changes without the interface changing.
        record(path: path, facts: facts, text: facts.role == "AXStaticText" ? value ?? "" : "")
        let mark = fingerprint(facts)
        if informative(facts, value: value) {
            if elements.count < limits.maxElements {
                elements.append(
                    Element(
                        path: path, depth: depth, facts: facts, value: value, secure: secure,
                        actions: node.actions(),
                        settable: !secure && textRoles.contains(facts.role) && node.valueSettable(),
                        fingerprint: mark, chain: chain, node: node))
            } else {
                truncated = true
            }
        }
        if !secure {
            descend(node, path: path, depth: depth, chain: digest([chain, mark]))
        }
    }

    private func informative(_ facts: NodeFacts, value: String?) -> Bool {
        if interactiveRoles.contains(facts.role) || isSecure(facts) {
            return true
        }
        if containerRoles.contains(facts.role) {
            return !facts.title.isEmpty || !facts.description.isEmpty
        }
        return !facts.title.isEmpty || !facts.description.isEmpty || !(value ?? "").isEmpty
    }
}
