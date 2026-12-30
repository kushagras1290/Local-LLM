import Foundation

/// A JSON value. The supervisor's previews and receipts have tool-specific shapes.
enum JSON: Codable, Sendable, Hashable {
    case null, bool(Bool), int(Int), double(Double), string(String), array([JSON]), object([String: JSON])

    init(from decoder: Decoder) throws {
        let box = try decoder.singleValueContainer()
        if box.decodeNil() { self = .null }
        else if let v = try? box.decode(Bool.self) { self = .bool(v) }
        else if let v = try? box.decode(Int.self) { self = .int(v) }
        else if let v = try? box.decode(Double.self) { self = .double(v) }
        else if let v = try? box.decode(String.self) { self = .string(v) }
        else if let v = try? box.decode([JSON].self) { self = .array(v) }
        else { self = .object(try box.decode([String: JSON].self)) }
    }

    func encode(to encoder: Encoder) throws {
        var box = encoder.singleValueContainer()
        switch self {
        case .null: try box.encodeNil()
        case .bool(let v): try box.encode(v)
        case .int(let v): try box.encode(v)
        case .double(let v): try box.encode(v)
        case .string(let v): try box.encode(v)
        case .array(let v): try box.encode(v)
        case .object(let v): try box.encode(v)
        }
    }

    subscript(key: String) -> JSON { if case .object(let o) = self { o[key] ?? .null } else { .null } }
    var string: String? { if case .string(let s) = self { s } else { nil } }
    var int: Int? { if case .int(let i) = self { i } else { nil } }
    var bool: Bool { if case .bool(let b) = self { b } else { false } }
    var array: [JSON] { if case .array(let a) = self { a } else { [] } }

    /// Plain text for display. Nothing is interpreted as markup.
    var text: String {
        switch self {
        case .null: "none"
        case .bool(let v): v ? "yes" : "no"
        case .int(let v): String(v)
        case .double(let v): String(v)
        case .string(let v): v
        case .array(let v): v.map(\.text).joined(separator: ", ")
        case .object(let v): v.sorted { $0.key < $1.key }.map { "\($0.key): \($0.value.text)" }.joined(separator: "; ")
        }
    }
}

struct WireError: LocalizedError, Sendable {
    let code: String
    let message: String
    var errorDescription: String? { message }
    static let offline = WireError(code: "OFFLINE", message: "SUAR is not running.")
}

struct AppPaths: Sendable {
    let socket: String
    let token: String

    init(environment: [String: String] = ProcessInfo.processInfo.environment) {
        let root = environment["SUAR_HOME"]
            ?? NSHomeDirectory() + "/Library/Application Support/SUAR"
        socket = root + "/run/suar.sock"
        token = root + "/run/token"
    }
}

/// One authenticated connection (C01). Blocking socket calls run on their own queue.
actor Wire {
    private static let maxFrame = 1_048_576
    private let descriptor: Int32
    private var session = ""
    private var waiting: [String: CheckedContinuation<JSON, Error>] = [:]
    private var closed = false
    nonisolated let events: AsyncStream<JSON>
    private let feed: AsyncStream<JSON>.Continuation

    private init(descriptor: Int32) {
        self.descriptor = descriptor
        (events, feed) = AsyncStream.makeStream(bufferingPolicy: .bufferingNewest(256))
    }

    static func connect(_ paths: AppPaths = AppPaths()) async throws -> Wire {
        guard let token = try? String(contentsOfFile: paths.token, encoding: .utf8) else { throw WireError.offline }
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { throw WireError.offline }
        var on: Int32 = 1
        setsockopt(descriptor, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(paths.socket.utf8)
        let room = MemoryLayout.size(ofValue: address.sun_path)
        guard bytes.count < room else { close(descriptor); throw WireError.offline }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        let status = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(descriptor, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard status == 0 else { close(descriptor); throw WireError.offline }
        let wire = Wire(descriptor: descriptor)
        Thread.detachNewThread { wire.readLoop() }
        do {
            let hello = try await wire.call("hello", [
                "client": .string("suar-mac"), "client_version": .string("0.2.0"),
                "supported_protocols": .array([.int(1)]), "token": .string(token),
            ])
            await wire.adopt(session: hello["session_id"].string ?? "")
        } catch {
            await wire.shutDown()
            throw error
        }
        return wire
    }

    /// One request on a connection of its own, for calls that may take long.
    static func once(_ method: String, _ params: [String: JSON] = [:]) async throws -> JSON {
        let wire = try await connect()
        do {
            let result = try await wire.call(method, params)
            await wire.shutDown()
            return result
        } catch {
            await wire.shutDown()
            throw error
        }
    }

    private func adopt(session: String) { self.session = session }

    func call(_ method: String, _ params: [String: JSON] = [:]) async throws -> JSON {
        guard !closed else { throw WireError.offline }
        let id = UUID().uuidString
        var request: [String: JSON] = [
            "v": .int(1), "id": .string(id), "method": .string(method), "params": .object(params),
        ]
        if !session.isEmpty { request["session"] = .string(session) }
        let body = try JSONEncoder().encode(JSON.object(request))
        guard body.count <= Self.maxFrame else { throw WireError(code: "INVALID", message: "That request is too large.") }
        var frame = Data()
        withUnsafeBytes(of: UInt32(body.count).bigEndian) { frame.append(contentsOf: $0) }
        frame.append(body)
        return try await withCheckedThrowingContinuation { continuation in
            waiting[id] = continuation
            if !write(frame) { shutDown() }
        }
    }

    private func write(_ data: Data) -> Bool {
        data.withUnsafeBytes { raw in
            var sent = 0
            while sent < raw.count {
                let count = Darwin.write(descriptor, raw.baseAddress! + sent, raw.count - sent)
                if count < 0 && errno == EINTR { continue }
                if count <= 0 { return false }
                sent += count
            }
            return true
        }
    }

    private nonisolated func readExactly(_ count: Int) -> Data? {
        var data = Data(count: count)
        let ok = data.withUnsafeMutableBytes { raw -> Bool in
            var got = 0
            while got < count {
                let n = Darwin.read(descriptor, raw.baseAddress! + got, count - got)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { return false }
                got += n
            }
            return true
        }
        return ok ? data : nil
    }

    private nonisolated func readLoop() {
        while let header = readExactly(4) {
            let length = header.reduce(0) { $0 << 8 | Int($1) }
            guard length > 0, length <= Self.maxFrame, let body = readExactly(length),
                  let message = try? JSONDecoder().decode(JSON.self, from: body) else { break }
            Task { await self.receive(message) }
        }
        Task {
            await self.shutDown()
            Darwin.close(self.descriptor)
        }
    }

    private func receive(_ message: JSON) {
        guard let id = message["id"].string, let continuation = waiting.removeValue(forKey: id) else {
            if message["method"].string == "event" { feed.yield(message["params"]) }
            return
        }
        if case .object = message["error"] {
            continuation.resume(throwing: WireError(
                code: message["error"]["code"].string ?? "INTERNAL",
                message: message["error"]["message"].string ?? "The request failed."))
        } else {
            continuation.resume(returning: message["result"])
        }
    }

    func shutDown() {
        guard !closed else { return }
        closed = true
        // The read loop closes the descriptor once this wakes it, so the number is never reused early.
        Darwin.shutdown(descriptor, SHUT_RDWR)
        feed.finish()
        for continuation in waiting.values { continuation.resume(throwing: WireError.offline) }
        waiting.removeAll()
    }
}
