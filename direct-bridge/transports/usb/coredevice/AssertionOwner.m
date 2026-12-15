// Codex, 2026-11-07. Session-owned native USB assertion helper. No RSD or pairing.
// Protocol reference (independent Objective-C implementation):
// pymobiledevice3 776d601cec83b894c3ad0eeee8ab4db375a46e4a, native_tunnel.py.
#import <Foundation/Foundation.h>
#import <xpc/xpc.h>
#import <IOKit/IOKitLib.h>
#import <arpa/inet.h>
#import <fcntl.h>
#import <signal.h>
#import <sys/stat.h>
#import <unistd.h>

static volatile sig_atomic_t interrupted = 0;
static void stopSignal(int sig) { (void)sig; interrupted = 1; }
static xpc_object_t dictGet(xpc_object_t value, const char *key) {
    return value && xpc_get_type(value) == XPC_TYPE_DICTIONARY
        ? xpc_dictionary_get_value(value, key) : nil;
}
static BOOL stringIs(xpc_object_t value, const char *expected) {
    return value && xpc_get_type(value) == XPC_TYPE_STRING &&
        strcmp(xpc_string_get_string_ptr(value), expected) == 0;
}
static BOOL enumIs(xpc_object_t value, const char *expected) {
    // Observed on this device: {rawCase: String, value: payload}. Do not infer
    // authentication from the numeric payload or from mere key presence.
    return stringIs(dictGet(value, "rawCase"), expected);
}
// Only search the selected device's connectionState, never arbitrary metadata.
static BOOL physicalState(xpc_object_t value, int depth) {
    if (!value || xpc_get_type(value) != XPC_TYPE_DICTIONARY || depth > 4) return NO;
    xpc_object_t physical = dictGet(value, "attachedPhysically");
    if (physical && xpc_get_type(physical) == XPC_TYPE_BOOL)
        return xpc_bool_get_value(physical);
    const char *keys[] = {"connected", "available", "_0", "value"};
    for (int i = 0; i < 4; i++) {
        if (physicalState(dictGet(value, keys[i]), depth + 1)) return YES;
    }
    return NO;
}
static BOOL admissible(xpc_object_t info) {
    xpc_object_t connection = dictGet(info, "connectionState");
    if (!enumIs(dictGet(info, "authState"), "authenticated")) return NO;
    xpc_object_t payload = dictGet(connection, "value");
    // Cold/warm observation: available carries attachedPhysically directly as
    // a Bool; connected carries a dictionary with attachedPhysically. Numeric
    // truthiness or unknown cases must never authorize the cold path.
    if (enumIs(connection, "available"))
        return payload && xpc_get_type(payload) == XPC_TYPE_BOOL && xpc_bool_get_value(payload);
    return enumIs(connection, "connected") && physicalState(payload, 0);
}
static xpc_object_t message(const char *name, xpc_object_t body) {
    xpc_object_t m = xpc_dictionary_create(NULL, NULL, 0);
    xpc_dictionary_set_string(m, "mangledTypeName", name);
    xpc_dictionary_set_value(m, "value", body);
    return m;
}
static xpc_object_t request(xpc_connection_t connection, dispatch_queue_t queue,
                            const char *name, xpc_object_t body, double seconds) {
    dispatch_semaphore_t done = dispatch_semaphore_create(0);
    __block xpc_object_t response = nil;
    xpc_connection_send_message_with_reply(connection, message(name, body), queue,
        ^(xpc_object_t reply) { response = reply; dispatch_semaphore_signal(done); });
    if (dispatch_semaphore_wait(done, dispatch_time(DISPATCH_TIME_NOW,
            (int64_t)(seconds * NSEC_PER_SEC))) != 0) return nil;
    return response;
}
static BOOL preflight(NSDictionary *json) {
    if (![json isKindOfClass:NSDictionary.class]) return NO;
    NSDictionary *result = json[@"result"];
    if (![result isKindOfClass:NSDictionary.class]) return NO;
    NSDictionary *c = result[@"connectionProperties"];
    if (![c isKindOfClass:NSDictionary.class]) return NO;
    return [c[@"pairingState"] isEqual:@"paired"] &&
        [c[@"transportType"] isEqual:@"wired"] &&
        [c[@"tunnelState"] isEqual:@"connected"];
}
static void status(const char *name) {
    // Fixed status codes only. Never print device identifiers, addresses or XPC objects.
    printf("{\"status\":\"%s\"}\n", name); fflush(stdout);
}
// Whitelisted schema observation only: never serialize a whole XPC dictionary.
static NSNumber *schemaType(xpc_object_t value) {
    if (!value) return @0;
    xpc_type_t t = xpc_get_type(value);
    if (t == XPC_TYPE_DICTIONARY) return @1;
    if (t == XPC_TYPE_STRING) return @2;
    if (t == XPC_TYPE_BOOL) return @3;
    if (t == XPC_TYPE_INT64) return @4;
    if (t == XPC_TYPE_UINT64) return @5;
    if (t == XPC_TYPE_ARRAY) return @6;
    if (t == XPC_TYPE_NULL) return @7;
    return @99;
}
static NSArray *topLevelSchemaKeys(xpc_object_t value) {
    NSMutableArray *keys = [NSMutableArray array];
    xpc_dictionary_apply(value, ^bool(const char *name, xpc_object_t child) {
        if (keys.count >= 32) return false;
        NSString *key = name ? [NSString stringWithUTF8String:name] : nil;
        BOOL plain = key && key.length <= 64 &&
            [key rangeOfString:@"^[A-Za-z_][A-Za-z_0-9]*$" options:NSRegularExpressionSearch].location != NSNotFound;
        if (key.length == 32 && [key rangeOfString:@"^[A-Fa-f0-9]{32}$"
                options:NSRegularExpressionSearch].location != NSNotFound) plain = NO;
        [keys addObject:@{@"key": plain ? key : @"redacted_key", @"type": schemaType(child)}];
        return true;
    });
    return keys;
}
static void schemaNode(xpc_object_t value, NSString *path, BOOL auth, int depth,
                       NSMutableArray *rows) {
    if (depth > 5 || rows.count >= 64) return;
    NSMutableDictionary *row = [@{@"path": path, @"type": schemaType(value)} mutableCopy];
    if (value && xpc_get_type(value) == XPC_TYPE_STRING) {
        row[@"enum"] = @"unrecognized";
        for (NSString *allowed in @[@"authenticated", @"unauthenticated", @"manualPairingInProgress",
                @"available", @"connected", @"unavailable", @"connectionInProgress",
                @"paired", @"unpaired", @"pairingInProgress"]) {
            if (stringIs(value, allowed.UTF8String)) { row[@"enum"] = allowed; break; }
        }
    }
    if (([path hasSuffix:@".attachedPhysically"] || [path isEqualToString:@"connectionState.value"]) &&
        value && xpc_get_type(value) == XPC_TYPE_BOOL)
        row[@"bool"] = @(xpc_bool_get_value(value));
    [rows addObject:row];
    if (!value || xpc_get_type(value) != XPC_TYPE_DICTIONARY) return;
    row[@"key_count"] = @(xpc_dictionary_get_count(value));
    // The two depth-zero state dictionaries alone expose key names and child
    // types. No unknown field values or child dictionaries are traversed.
    if (depth == 0) row[@"actual_keys"] = topLevelSchemaKeys(value);
    NSArray *keys = auth
        ? @[@"raw", @"rawCase", @"value", @"authenticated", @"unauthenticated", @"manualPairingInProgress", @"_0"]
        : @[@"raw", @"rawCase", @"value", @"connected", @"available", @"unavailable", @"connectionInProgress", @"_0", @"attachedPhysically"];
    for (NSString *key in keys) {
        xpc_object_t child = dictGet(value, key.UTF8String);
        if (child) schemaNode(child, [path stringByAppendingFormat:@".%@", key], auth, depth + 1, rows);
    }
}
static NSData *guardSchema(xpc_object_t info) {
    NSMutableArray *rows = [NSMutableArray array];
    schemaNode(dictGet(info, "authState"), @"authState", YES, 0, rows);
    schemaNode(dictGet(info, "connectionState"), @"connectionState", NO, 0, rows);
    return [NSJSONSerialization dataWithJSONObject:@{@"status": @"selected_guard_schema", @"fields": rows}
        options:0 error:NULL];
}
static void printGuardSchema(xpc_object_t info) {
    NSData *data = guardSchema(info);
    if (data) { fwrite(data.bytes, 1, data.length, stdout); putchar('\n'); fflush(stdout); }
    xpc_object_t endpoint = dictGet(info, "endpoint");
    printf("{\"status\":\"selected_endpoint_schema\",\"present\":%s,\"xpc_endpoint\":%s}\n",
        endpoint ? "true" : "false",
        endpoint && xpc_get_type(endpoint) == XPC_TYPE_ENDPOINT ? "true" : "false");
    fflush(stdout);
}
static NSString *normalizedSerial(NSString *s);
static int selfTest(void) {
    if (![normalizedSerial(@"ABCD-0123") isEqual:normalizedSerial(@"abcd0123")] ||
        [normalizedSerial(@"ABCD-0123") isEqual:normalizedSerial(@"abcd0124")]) return 20;
    xpc_object_t info = xpc_dictionary_create(NULL, NULL, 0);
    xpc_object_t state = xpc_dictionary_create(NULL, NULL, 0);
    xpc_object_t connected = xpc_dictionary_create(NULL, NULL, 0);
    xpc_object_t auth = xpc_dictionary_create(NULL, NULL, 0);
    xpc_dictionary_set_string(auth, "rawCase", "authenticated");
    xpc_dictionary_set_int64(auth, "value", 0);
    xpc_dictionary_set_value(info, "authState", auth);
    xpc_dictionary_set_bool(connected, "attachedPhysically", true);
    xpc_dictionary_set_string(state, "rawCase", "connected");
    xpc_dictionary_set_value(state, "value", connected);
    xpc_dictionary_set_value(info, "connectionState", state);
    if (!admissible(info)) return 1;
    xpc_dictionary_set_bool(connected, "attachedPhysically", false);
    if (admissible(info)) return 2;
    xpc_dictionary_set_bool(connected, "attachedPhysically", true);
    xpc_dictionary_set_string(auth, "rawCase", "unauthenticated");
    if (admissible(info)) return 3;
    xpc_dictionary_set_string(auth, "rawCase", "unknown");
    if (admissible(info)) return 9;
    xpc_dictionary_set_string(auth, "rawCase", "authenticated");
    xpc_dictionary_set_string(state, "rawCase", "available");
    if (admissible(info)) return 10; // available with a dictionary is not the observed schema.
    xpc_dictionary_set_bool(state, "value", true);
    if (!admissible(info)) return 21; // exact cold-start fixture
    xpc_dictionary_set_bool(state, "value", false);
    if (admissible(info)) return 22;
    xpc_dictionary_set_int64(state, "value", 1);
    if (admissible(info)) return 23;
    xpc_dictionary_set_bool(state, "value", true);
    xpc_dictionary_set_string(state, "rawCase", "unknown");
    if (admissible(info)) return 11;
    xpc_dictionary_set_string(state, "rawCase", "connected");
    if (admissible(info)) return 24; // connected must retain its explicit dictionary.
    xpc_dictionary_set_value(state, "value", connected);
    // A numeric auth payload never grants access when rawCase is unknown.
    xpc_dictionary_set_int64(auth, "value", 1);
    if (!admissible(info)) return 12;
    xpc_dictionary_set_value(info, "connectionState", nil);
    if (admissible(info)) return 4;
    NSDictionary *good = @{@"result": @{@"connectionProperties": @{
        @"pairingState": @"paired", @"transportType": @"wired", @"tunnelState": @"connected"}}};
    if (!preflight(good) || preflight(@{})) return 5;
    for (NSString *key in @[@"pairingState", @"transportType", @"tunnelState"]) {
        NSMutableDictionary *wrong = [good[@"result"][@"connectionProperties"] mutableCopy];
        wrong[key] = @"unknown";
        if (preflight(@{@"result": @{@"connectionProperties": wrong}})) return 6;
    }
    xpc_dictionary_set_string(info, "authState", "private-value-must-not-appear");
    xpc_dictionary_set_string(info, "udid", "private-value-must-not-appear");
    xpc_dictionary_set_string(connected, "unrelated", "private-value-must-not-appear");
    xpc_dictionary_set_value(info, "connectionState", state);
    NSString *schema = [[NSString alloc] initWithData:guardSchema(info) encoding:NSUTF8StringEncoding];
    if ([schema containsString:@"private-value"] || [schema containsString:@"unrelated"] ||
        [schema containsString:@"udid"] || ![schema containsString:@"attachedPhysically"] ||
        ![schema containsString:@"unrecognized"]) return 7;
    xpc_object_t unknown = xpc_dictionary_create(NULL, NULL, 0);
    xpc_dictionary_set_string(unknown, "unknown_schema_key", "private-value-must-not-appear");
    xpc_dictionary_set_string(unknown, "udid", "private-value-must-not-appear");
    xpc_dictionary_set_string(unknown, "12345678901234567890", "private-value-must-not-appear");
    xpc_dictionary_set_value(info, "authState", unknown);
    schema = [[NSString alloc] initWithData:guardSchema(info) encoding:NSUTF8StringEncoding];
    if ([schema containsString:@"private-value"] || [schema containsString:@"12345678901234567890"] ||
        ![schema containsString:@"unknown_schema_key"] || ![schema containsString:@"redacted_key"]) return 8;
    status("offline_guards_passed"); return 0;
}
static NSString *normalizedSerial(NSString *s) {
    return [[[s componentsSeparatedByCharactersInSet:
        NSCharacterSet.alphanumericCharacterSet.invertedSet] componentsJoinedByString:@""] lowercaseString];
}
static BOOL physicallyPresent(NSString *udid) {
    io_iterator_t iterator = IO_OBJECT_NULL;
    if (IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching("IOUSBHostDevice"),
                                    &iterator) != KERN_SUCCESS) return NO;
    NSString *wanted = normalizedSerial(udid);
    BOOL found = NO;
    io_service_t entry;
    while ((entry = IOIteratorNext(iterator))) {
        // SDK USBSpec.h documents kUSBSerialNumberString as this registry key.
        CFTypeRef value = IORegistryEntryCreateCFProperty(entry, CFSTR("USB Serial Number"),
                                                        kCFAllocatorDefault, 0);
        if (value && CFGetTypeID(value) == CFStringGetTypeID() &&
            [normalizedSerial((__bridge NSString *)value) isEqualToString:wanted]) found = YES;
        if (value) CFRelease(value);
        IOObjectRelease(entry);
        if (found) break;
    }
    IOObjectRelease(iterator);
    return found;
}
static NSUInteger physicalIOSCount(void) {
    io_iterator_t iterator = IO_OBJECT_NULL;
    if (IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching("IOUSBHostDevice"),
                                    &iterator) != KERN_SUCCESS) return 0;
    NSUInteger count = 0;
    io_service_t entry;
    while ((entry = IOIteratorNext(iterator))) {
        CFTypeRef raw = IORegistryEntryCreateCFProperty(entry, CFSTR("USB Product Name"), kCFAllocatorDefault, 0);
        if (raw && CFGetTypeID(raw) == CFStringGetTypeID()) {
            NSString *name = (__bridge NSString *)raw;
            if ([name hasPrefix:@"iPhone"] || [name hasPrefix:@"iPad"] || [name hasPrefix:@"iPod"]) count++;
        }
        if (raw) CFRelease(raw);
        IOObjectRelease(entry);
    }
    IOObjectRelease(iterator);
    return count;
}
static BOOL writeEndpoint(NSString *path, NSString *ip, pid_t parent, double created) {
    NSDictionary *value = @{@"production": @YES, @"owner_pid": @(getpid()), @"parent_pid": @(parent),
        @"created_unix_s": @(created), @"updated_unix_s": @(NSDate.date.timeIntervalSince1970),
        @"tunnelIPAddress": ip, @"attached_physically": @YES};
    NSData *data = [NSJSONSerialization dataWithJSONObject:value options:0 error:NULL];
    NSString *tmp = [path stringByAppendingFormat:@".%d.tmp", getpid()];
    int fd = open(tmp.fileSystemRepresentation, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
    if (fd < 0) return NO;
    BOOL ok = data && write(fd, data.bytes, data.length) == (ssize_t)data.length && fsync(fd) == 0;
    close(fd);
    if (ok) ok = rename(tmp.fileSystemRepresentation, path.fileSystemRepresentation) == 0;
    if (!ok) unlink(tmp.fileSystemRepresentation);
    return ok;
}
int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc == 2 && strcmp(argv[1], "--self-test") == 0) return selfTest();
        BOOL observeOnly = argc == 4 && strcmp(argv[3], "--observe-browse") == 0;
        if ((argc != 3 && !observeOnly) || geteuid() == 0) {
            fprintf(stderr, "Usage: AssertionOwner PRIVATE_ENDPOINT_JSON PARENT_PID [--observe-browse]\n"); return 64;
        }
        char *end = NULL;
        long parsedParent = strtol(argv[2], &end, 10);
        if (!end || *end || parsedParent <= 1 || parsedParent > INT_MAX || getppid() != parsedParent) {
            status("parent_mismatch"); return 65;
        }
        pid_t parent = (pid_t)parsedParent;
        NSString *output = @(argv[1]);
        int reserved = open(output.fileSystemRepresentation, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
        if (reserved < 0) { status("endpoint_file_unavailable"); return 65; }
        close(reserved);
        signal(SIGINT, stopSignal); signal(SIGTERM, stopSignal); signal(SIGHUP, stopSignal);
        dispatch_queue_t q = dispatch_queue_create("stream.usb.assertion-owner", DISPATCH_QUEUE_SERIAL);
        NSMutableDictionary<NSString *, id> *records = [NSMutableDictionary dictionary];
        __block BOOL invalid = NO;
        xpc_connection_t browse = xpc_connection_create_mach_service(
            "com.apple.CoreDevice.remotepairingd", q, 0);
        xpc_connection_t device = nil;
        xpc_object_t assertionID = nil;
        NSString *selectedID = nil;
        const char *reason = "waiting_device";
        int result = 1;
        @try {
            xpc_connection_set_event_handler(browse, ^(xpc_object_t event) {
                if (xpc_get_type(event) == XPC_TYPE_ERROR) { invalid = YES; return; }
                xpc_object_t info = dictGet(dictGet(dictGet(dictGet(event, "value"), "deviceFound"), "_0"), "deviceInfo");
                xpc_object_t identifier = dictGet(info, "udid");
                if (!identifier || xpc_get_type(identifier) != XPC_TYPE_STRING) return;
                const char *raw = xpc_string_get_string_ptr(identifier);
                NSString *key = raw ? [NSString stringWithUTF8String:raw] : nil;
                if (key.length) records[key] = info;
            });
            xpc_connection_activate(browse);
            xpc_object_t body = xpc_dictionary_create(NULL, NULL, 0);
            xpc_dictionary_set_bool(body, "currentDevicesOnly", false);
            xpc_connection_send_message_with_reply(browse, message("RemotePairing.BrowseRequest", body), q,
                ^(xpc_object_t reply) { if (xpc_get_type(reply) == XPC_TYPE_ERROR) invalid = YES; });
            // Collect a bounded initial snapshot rather than selecting the first callback.
            double discoveryDeadline = NSProcessInfo.processInfo.systemUptime + 1.5;
            while (!interrupted && getppid() == parent && NSProcessInfo.processInfo.systemUptime < discoveryDeadline)
                [NSThread sleepForTimeInterval:0.1];
            __block NSDictionary *snapshot = nil;
            __block BOOL unavailable = NO;
            dispatch_sync(q, ^{ snapshot = [records copy]; unavailable = invalid; });
            NSMutableArray<NSString *> *physical = [NSMutableArray array];
            for (NSString *key in snapshot) if (physicallyPresent(key)) [physical addObject:key];
            if (unavailable || interrupted || getppid() != parent) reason = "browse_unavailable";
            else if (physical.count > 1 || physicalIOSCount() > 1) reason = "ambiguous_wired_devices";
            else if (physical.count == 1 && physicalIOSCount() == 1) {
                selectedID = physical.firstObject;
                xpc_object_t info = snapshot[selectedID];
                xpc_object_t endpoint = dictGet(info, "endpoint");
                if (observeOnly) {
                    printGuardSchema(info);
                    result = 0; reason = "browse_observation_complete";
                } else if (!admissible(info) || !endpoint || xpc_get_type(endpoint) != XPC_TYPE_ENDPOINT) {
                    reason = "waiting_authenticated_wired_device";
                } else {
                    device = xpc_connection_create_from_endpoint((xpc_endpoint_t)endpoint);
                    xpc_connection_set_target_queue(device, q);
                    xpc_connection_set_event_handler(device, ^(xpc_object_t event) {
                        if (xpc_get_type(event) == XPC_TYPE_ERROR) invalid = YES;
                    });
                    xpc_connection_activate(device);
                    xpc_object_t flags = xpc_dictionary_create(NULL, NULL, 0);
                    xpc_dictionary_set_int64(flags, "flags", 0);
                    xpc_object_t response = dictGet(request(device, q,
                        "RemotePairing.CreateAssertionCommand", flags, 5), "response");
                    assertionID = dictGet(response, "assertionIdentifier");
                    xpc_object_t ipValue = dictGet(dictGet(response, "info"), "tunnelIPAddress");
                    const char *ip = ipValue && xpc_get_type(ipValue) == XPC_TYPE_STRING
                        ? xpc_string_get_string_ptr(ipValue) : NULL;
                    struct in6_addr address;
                    if (!assertionID || !ip || inet_pton(AF_INET6, ip, &address) != 1 ||
                        (address.s6_addr[0] & 0xfe) != 0xfc) reason = "assertion_response_rejected";
                    else {
                        NSString *ipString = @(ip);
                        double created = NSDate.date.timeIntervalSince1970;
                        reason = "parent_or_signal";
                        while (!interrupted && getppid() == parent) {
                            dispatch_sync(q, ^{ snapshot = [records copy]; unavailable = invalid; });
                            if (unavailable || !admissible(snapshot[selectedID])) {
                                reason = "device_state_changed"; break;
                            }
                            if (!physicallyPresent(selectedID)) { reason = "physical_device_detached"; break; }
                            NSUInteger count = 0;
                            for (NSString *key in snapshot) if (physicallyPresent(key)) count++;
                            if (count != 1 || physicalIOSCount() != 1) { reason = "ambiguous_wired_devices"; break; }
                            if (!writeEndpoint(output, ipString, parent, created)) {
                                reason = "endpoint_write_failed"; break;
                            }
                            if (result != 0) { result = 0; status("assertion_held"); }
                            double tick = NSProcessInfo.processInfo.systemUptime + 1;
                            while (!interrupted && getppid() == parent && NSProcessInfo.processInfo.systemUptime < tick)
                                [NSThread sleepForTimeInterval:0.1];
                        }
                    }
                }
            }
        } @catch (NSException *exception) {
            (void)exception; result = 1; reason = "local_exception";
        } @finally {
            unlink(output.fileSystemRepresentation);
            if (assertionID && device) {
                xpc_object_t body = xpc_dictionary_create(NULL, NULL, 0);
                xpc_dictionary_set_value(body, "assertionIdentifier", assertionID);
                xpc_object_t reply = request(device, q, "RemotePairing.ReleaseAssertionRequest", body, 2);
                status(dictGet(reply, "response") ? "assertion_release_replied" : "assertion_release_unconfirmed");
            }
            if (device) xpc_connection_cancel(device);
            if (browse) xpc_connection_cancel(browse);
            dispatch_sync(q, ^{});
        }
        status(reason); return result;
    }
}
