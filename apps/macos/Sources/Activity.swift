import SwiftUI

/// Shown on every screen while a voice session exists, so an open microphone is never out of sight.
struct VoiceBanner: View {
    let store: Store

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: "mic.fill").font(.title2).foregroundStyle(.red).accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 1) {
                Text(title).font(.headline)
                if let microphone = store.session["microphone"].string, microphone != "CLOSED" {
                    Text(verbatim: "Microphone: \(microphone)").font(.caption).foregroundStyle(.secondary)
                }
                if let word = store.session["wake_word"].string {
                    Text(verbatim: "Start each request with “\(word)”").font(.caption).foregroundStyle(.secondary)
                }
            }
            .accessibilityElement(children: .combine)
            Spacer()
            if store.session["state"].string == "SPEAKING" {
                Button("Skip") { store.stopTalking() }
            }
            if store.session["state"].string == "CONFIRMING", store.showActivity || store.selected != nil {
                Button("Review") { store.openChat(store.head) }
            }
            Button("Stop listening") { store.stopListening() }.buttonStyle(.borderedProminent).tint(.red)
        }
        .padding(.horizontal, 14).padding(.vertical, 8)
        .background(.red.opacity(0.12))
    }

    private var title: String {
        switch store.session["state"].string {
        case nil, "OFF", "ACTIVATING": "Opening the microphone"
        case "LISTENING": "Listening"
        case "TRANSCRIBING": "Hearing you"
        case "CONFIRMING": "Check what was heard"
        case "THINKING": "Working on your request"
        case "SPEAKING": "Speaking"
        case let other?: other
        }
    }
}

struct Activity: View {
    @Bindable var store: Store

    var body: some View {
        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 10) {
                HealthLine(store: store)
            }
            .padding(.horizontal, 14).padding(.top, 10).padding(.bottom, 8)
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if store.features[store.tab.feature] == .null {
                        Note("\(store.tab.rawValue) is not available from this supervisor.")
                    } else {
                        switch store.tab {
                        case .schedules: Schedules(store: store)
                        case .memory: Memories(store: store)
                        case .skills: Skills(store: store)
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 14).padding(.bottom, 14)
            }
        }
        .confirmationDialog(store.removal?.title ?? "", isPresented: Binding(
            get: { store.removal != nil }, set: { if !$0 { store.removal = nil } }
        ), presenting: store.removal) { removal in
            Button(removal.button, role: .destructive) { store.remove(removal) }
        } message: { Text(verbatim: $0.message) }
    }
}

private extension ActivityTab {
    /// The key of this area in `system.status` → `features`.
    var feature: String {
        switch self {
        case .schedules: "schedule"
        case .memory: "memory"
        case .skills: "skills"
        }
    }
}

private struct Note: View {
    let text: String
    init(_ text: String) { self.text = text }
    var body: some View {
        Text(text).font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
    }
}

private struct Card<Content: View>: View {
    @ViewBuilder let content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 6) { content }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(10)
            .background(.quaternary.opacity(0.5), in: .rect(cornerRadius: 8))
            .accessibilityElement(children: .contain)
    }
}

struct HealthLine: View {
    let store: Store

    var body: some View {
        let checks = store.health["checks"].array
        let problems = checks.filter { $0["status"].string == "PROBLEM" }
        let unavailable = checks.filter { $0["status"].string == "UNAVAILABLE" }.count
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                if store.checkingHealth {
                    ProgressView().controlSize(.small)
                    Text("Checking health")
                } else if store.health == .null {
                    Text("Health not checked")
                } else {
                    let healthy = store.health["healthy"].bool
                    Image(systemName: healthy ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                        .foregroundStyle(healthy ? .green : .orange).accessibilityHidden(true)
                    Text(healthy ? "Healthy: \(checks.count) checks, \(unavailable) unavailable"
                         : "Problems: \(problems.count) of \(checks.count) checks")
                }
                Spacer()
                Button("Check again") { store.checkHealth() }.buttonStyle(.link).disabled(store.checkingHealth)
            }
            if !problems.isEmpty {
                // Bounded, so many problems never push the area below off the window.
                ScrollView {
                    VStack(alignment: .leading, spacing: 2) {
                        ForEach(problems, id: \.self) { check in
                            Text(verbatim: "\(check["check"].text): \(check["detail"].text)")
                                .font(.caption).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 64).fixedSize(horizontal: false, vertical: true)
            }
        }
        .font(.callout)
    }
}

private struct Schedules: View {
    @Bindable var store: Store

    var body: some View {
        if store.schedules.isEmpty { Note("No schedules.") }
        ForEach(store.schedules) { schedule in
            Card {
                Text(verbatim: schedule.title).font(.headline).lineLimit(2)
                if !schedule.name.isEmpty { Text(verbatim: schedule.objective).lineLimit(2) }
                Note("\(schedule.kind), \(schedule.when), \(schedule.timezone)")
                Text(verbatim: schedule.nextRun.map { "Next run: \($0)" } ?? "No next run").font(.callout)
                if let last = schedule.lastRun { Note("Last run: \(last)") }
                HStack {
                    Text(verbatim: schedule.status + (schedule.reason.map { ": \($0)" } ?? ""))
                        .font(.caption).foregroundStyle(schedule.status == "ACTIVE" ? .secondary : Color.orange)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    if schedule.status == "ACTIVE" { Button("Pause") { store.pause(schedule.id) } }
                    if schedule.status == "PAUSED" { Button("Resume") { store.resume(schedule.id) } }
                    Button("Delete…", role: .destructive) { store.removal = schedule.removal }
                }
                .controlSize(.small)
            }
        }
    }
}

private struct Memories: View {
    @Bindable var store: Store

    var body: some View {
        if !store.lessons.isEmpty {
            Text("Learned from you").font(.subheadline).foregroundStyle(.secondary)
            ForEach(store.lessons, id: \.["lesson_id"]) { lesson in
                Card {
                    HStack(alignment: .firstTextBaseline) {
                        Text(verbatim: lesson["content"].text).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                        Spacer()
                        Button("Forget") { store.forget(lesson["lesson_id"].text) }.controlSize(.small)
                    }
                }
            }
        }
        if !store.suggested.isEmpty {
            Text("Suggested, waiting for you").font(.subheadline).foregroundStyle(.secondary)
            ForEach(store.suggested) { memory in
                Card {
                    // In full: nothing is confirmed that was not on screen.
                    Text(verbatim: memory.content).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                    Note("\(memory.kind), \(memory.origin), folder \(memory.scope)")
                    Text(verbatim: memory.provenance.text).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                    HStack {
                        Spacer()
                        Button("Delete…", role: .destructive) { store.removal = memory.removal }
                        Button("Confirm") { store.confirm(memory.id) }.buttonStyle(.borderedProminent)
                    }
                    .controlSize(.small)
                }
            }
            if store.moreSuggested { Note("Older suggestions are not shown: suar memory list --state suggested") }
        }
        if !store.memories.isEmpty {
            Text("Remembered").font(.subheadline).foregroundStyle(.secondary)
            ForEach(store.memories) { memory in
                Card {
                    Text(verbatim: memory.content).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                    HStack {
                        Note("\(memory.kind), \(memory.origin), folder \(memory.scope)")
                        Spacer()
                        Button("Delete…", role: .destructive) { store.removal = memory.removal }.controlSize(.small)
                    }
                }
            }
            if store.moreMemories { Note("Older memories are not shown: suar memory list") }
        }
        if store.suggested.isEmpty && store.memories.isEmpty { Note("No saved memories.") }
    }
}

private struct Skills: View {
    @Bindable var store: Store

    var body: some View {
        if store.skills.isEmpty { Note("No skills are stored.") }
        ForEach(store.skills) { skill in
            Card {
                HStack(alignment: .firstTextBaseline) {
                    Text(verbatim: skill.id).font(.headline)
                    Spacer()
                    Text(verbatim: skill.state).font(.caption)
                        .foregroundStyle(skill.state == "ACTIVE" ? .green : skill.state == "REVOKED" ? .red : Color.orange)
                }
                Note("\(skill.effect), \(skill.network ? "uses the network" : "no network"), from \(skill.source), \(skill.tests)")
                if let reason = skill.revokeReason { Note("Revoked: \(reason)") }
                if skill.state != "REVOKED" {
                    HStack {
                        Spacer()
                        Button("Revoke…", role: .destructive) { store.removal = skill.removal }
                    }
                    .controlSize(.small)
                }
            }
        }
        if !store.skills.isEmpty { Note("Skills are reviewed and approved on the command line: suar skill show NAME") }
    }
}
