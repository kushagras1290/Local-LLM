import Foundation

// Rows of the Activity area. Field names are those the supervisor's methods return.

enum ActivityTab: String, CaseIterable {
    case schedules = "Schedules", memory = "Memory", skills = "Skills"
}

/// A destructive request, held until the owner confirms it.
struct Removal {
    let title: String
    let message: String
    let button: String
    let method: String
    let params: [String: JSON]
}

struct ScheduleRow: Identifiable, Hashable {
    let id: String
    let name: String
    let kind: String
    let objective: String
    let status: String
    let reason: String?
    let when: String
    let timezone: String
    let nextRun: String?
    let lastRun: String?

    init(_ json: JSON) {
        id = json["schedule_id"].string ?? ""
        name = json["name"].string ?? ""
        kind = json["kind"].string ?? ""
        objective = json["objective"].string ?? ""
        status = json["status"].string ?? "UNKNOWN"
        reason = json["reason"].string
        when = json["when"].string ?? ""
        timezone = json["timezone"].string ?? ""
        nextRun = json["next_local"].string.map(Self.readable)
        lastRun = json["last_run"]["outcome"].string.map { outcome in
            outcome + (json["last_run"]["occurrence_local"].string.map { " " + Self.readable($0) } ?? "")
        }
    }

    /// The time stays in the schedule's own zone, as sent; only the "T" goes.
    private static func readable(_ local: String) -> String { local.replacingOccurrences(of: "T", with: " ") }

    var title: String { name.isEmpty ? objective : name }

    var removal: Removal {
        Removal(title: "Delete this schedule?", message: "“\(title.prefix(200))” will never run again. Its history stays.",
                button: "Delete schedule", method: "schedule.delete", params: ["schedule": .string(id)])
    }
}

struct MemoryRow: Identifiable, Hashable {
    let id: String
    let content: String
    let kind: String
    let origin: String
    let state: String
    let scope: String
    let provenance: JSON

    init(_ json: JSON) {
        id = json["memory_id"].string ?? ""
        content = json["content"].string ?? ""
        kind = json["kind"].string ?? ""
        origin = json["origin"].string ?? ""
        state = json["state"].string ?? ""
        scope = json["scope_id"].string ?? ""
        provenance = json["provenance"]
    }

    var removal: Removal {
        Removal(title: "Delete this memory?",
                message: "“\(content.prefix(200))” and its earlier wordings are removed. This cannot be undone.",
                button: "Delete memory", method: "memory.delete", params: ["memory_id": .string(id)])
    }
}

struct SkillRow: Identifiable, Hashable {
    let name: String
    let version: String
    let state: String
    let effect: String
    let source: String
    let network: Bool
    let testsPassed: JSON
    let revokeReason: String?
    var id: String { name + " " + version }

    init(_ json: JSON) {
        name = json["name"].string ?? ""
        version = json["version"].string ?? ""
        state = json["state"].string ?? "UNKNOWN"
        effect = json["effect"].string ?? ""
        source = json["source"].string ?? ""
        network = json["network"].bool
        testsPassed = json["tests_passed"]
        revokeReason = json["revoke_reason"].string
    }

    var tests: String {
        testsPassed == .null ? "untested" : testsPassed.bool ? "tests passed" : "tests failed"
    }

    var removal: Removal {
        Removal(title: "Revoke \(name) \(version)?",
                message: "This version can never run again, and its running processes are stopped.",
                button: "Revoke", method: "skill.revoke", params: ["skill": .string(name), "version": .string(version)])
    }
}
