import 'dart:convert';
import 'package:shared_preferences/shared_preferences.dart';

/// On-device JSON cache for interactions and schedule data.
///
/// Persists the last successful API response to [SharedPreferences] so the
/// app can show data immediately on launch and continue working while offline.
///
/// Key scheme (all profile-scoped):
///   interactions_<profileId>       → JSON-encoded envelope (see below)
///   interactions_ts_<profileId>    → ISO-8601 timestamp of last save
///   schedule_<profileId>_<date>    → JSON-encoded Map
///   schedule_ts_<profileId>_<date> → ISO-8601 timestamp of last save
///
/// The interactions envelope is
///   {"interactions": [...], "coverage": {...}, "unchecked": [...],
///    "review_status": "…"}
/// because the coverage ledger and the unchecked list are part of the answer:
/// caching the alert list alone made an offline screen unable to say *what* it
/// had not checked, and a reader cannot tell "nothing found" from "not looked
/// at". Older caches that stored a bare list are still read, and are treated as
/// incomplete coverage rather than as a clean bill of health.
///
/// All methods are static and async. Every call is wrapped in try/catch —
/// a cache failure will never crash the app; it simply returns null.
class CacheMiss {
  final String scheduleStatus;
  final List<dynamic> medications;

  const CacheMiss({
    this.scheduleStatus = '',
    this.medications = const [],
  });
}

class LocalCacheService {
  // ── Key helpers ──────────────────────────────────────────────────────────────

  static String _interactionsKey(String profileId) =>
      'interactions_$profileId';

  static String _interactionsTsKey(String profileId) =>
      'interactions_ts_$profileId';

  static String _scheduleKey(String profileId, String date) =>
      'schedule_${profileId}_$date';

  static String _scheduleTsKey(String profileId, String date) =>
      'schedule_ts_${profileId}_$date';

  static String _medicationsKey(String profileId) => 'medications_$profileId';

  static String _medicationsTsKey(String profileId) =>
      'medications_ts_$profileId';

  static const _pendingKey = 'pending_writes';
  static const _ackedKey = 'acked_writes';
  static const _hiddenKey = 'health_cache_hidden';

  static bool healthCacheVisible = true;
  static int healthCacheEpoch = 0;

  // ── Interactions ─────────────────────────────────────────────────────────────

  /// Persists an interactions response for [profileId].
  ///
  /// [coverage], [unchecked] and [reviewStatus] are stored alongside the alert
  /// list so that the offline screen can still say what was not checked. Also
  /// writes the current timestamp so callers can show "as of <time>".
  static Future<void> saveInteractions(
    String profileId,
    List<dynamic> interactions, {
    Map<String, dynamic>? coverage,
    List<dynamic>? unchecked,
    String? reviewStatus,
  }) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final envelope = <String, dynamic>{
        'interactions': interactions,
        'coverage': coverage ?? <String, dynamic>{},
        'unchecked': unchecked ?? <dynamic>[],
        'review_status': reviewStatus ?? '',
      };
      await prefs.setString(_interactionsKey(profileId), jsonEncode(envelope));
      await prefs.setString(
        _interactionsTsKey(profileId),
        DateTime.now().toIso8601String(),
      );
    } catch (_) {
      // Cache write failures are non-fatal — silently ignored.
    }
  }

  static Future<bool> _cacheAllowed() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      healthCacheVisible = !(prefs.getBool(_hiddenKey) ?? false);
    } catch (_) {}
    return healthCacheVisible;
  }

  /// Returns the cached interactions envelope, or null if nothing is stored.
  ///
  /// A legacy bare-list cache is wrapped in an envelope with empty coverage, so
  /// callers never mistake "we did not store the coverage" for "all checked".
  static Future<Map<String, dynamic>?> loadInteractions(String profileId) async {
    if (!await _cacheAllowed()) return null;
    try {
      final prefs = await SharedPreferences.getInstance();
      final raw = prefs.getString(_interactionsKey(profileId));
      if (raw == null) return null;
      final decoded = jsonDecode(raw);
      if (decoded is List) {
        return <String, dynamic>{
          'interactions': decoded,
          'coverage': <String, dynamic>{},
          'unchecked': <dynamic>[],
          'review_status': '',
        };
      }
      return Map<String, dynamic>.from(decoded as Map);
    } catch (_) {
      return null;
    }
  }

  /// Returns when interactions were last saved, or null if never cached.
  static Future<DateTime?> loadInteractionsCachedAt(String profileId) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final ts = prefs.getString(_interactionsTsKey(profileId));
      if (ts == null) return null;
      return DateTime.tryParse(ts);
    } catch (_) {
      return null;
    }
  }

  /// Removes cached interactions for [profileId] (e.g. after profile switch).
  static Future<void> clearInteractions(String profileId) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.remove(_interactionsKey(profileId));
      await prefs.remove(_interactionsTsKey(profileId));
    } catch (_) {}
  }

  // ── Schedule ──────────────────────────────────────────────────────────────────

  /// Persists [schedule] map for [profileId] on [date] (ISO-8601 date string).
  static Future<void> saveSchedule(
    String profileId,
    String date,
    Map<String, dynamic> schedule,
  ) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(_scheduleKey(profileId, date), jsonEncode(schedule));
      await prefs.setString(
        _scheduleTsKey(profileId, date),
        DateTime.now().toIso8601String(),
      );
    } catch (_) {}
  }

  /// Returns the cached schedule for [profileId] on [date], or null if missing.
  static Future<Map<String, dynamic>?> loadSchedule(
    String profileId,
    String date,
  ) async {
    if (!await _cacheAllowed()) return null;
    try {
      final prefs = await SharedPreferences.getInstance();
      final raw = prefs.getString(_scheduleKey(profileId, date));
      if (raw == null) return null;
      return Map<String, dynamic>.from(jsonDecode(raw) as Map);
    } catch (_) {
      return null;
    }
  }

  /// Drops one profile's cached schedule without hiding the rest of the
  /// health cache. Used when a linked-patient read is revoked.
  static Future<void> clearSchedule(String profileId, String date) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.remove(_scheduleKey(profileId, date));
      await prefs.remove(_scheduleTsKey(profileId, date));
    } catch (_) {}
  }

  static CacheMiss emptyMiss() => const CacheMiss();

  /// Returns when the schedule for [profileId] on [date] was last saved.
  static Future<DateTime?> loadScheduleCachedAt(
    String profileId,
    String date,
  ) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final ts = prefs.getString(_scheduleTsKey(profileId, date));
      if (ts == null) return null;
      return DateTime.tryParse(ts);
    } catch (_) {
      return null;
    }
  }

  static Future<void> saveMedications(
    String profileId,
    List<dynamic> medications, {
    Map<String, dynamic>? coverage,
  }) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(
        _medicationsKey(profileId),
        jsonEncode({
          'medications': medications,
          'coverage': coverage ?? <String, dynamic>{},
        }),
      );
      await prefs.setString(
        _medicationsTsKey(profileId),
        DateTime.now().toIso8601String(),
      );
    } catch (_) {}
  }

  static Future<List<dynamic>> loadMedications(String profileId) async {
    if (!await _cacheAllowed()) return [];
    try {
      final prefs = await SharedPreferences.getInstance();
      final raw = prefs.getString(_medicationsKey(profileId));
      if (raw == null) return [];
      final decoded = jsonDecode(raw);
      if (decoded is Map && decoded['medications'] is List) {
        return List<dynamic>.from(decoded['medications'] as List);
      }
      return [];
    } catch (_) {
      return [];
    }
  }

  static Future<List<Map<String, dynamic>>> pendingWrites() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final raw = prefs.getString(_pendingKey);
      if (raw == null) return [];
      final decoded = jsonDecode(raw);
      if (decoded is! List) return [];
      return decoded
          .map((e) => Map<String, dynamic>.from(e as Map))
          .where((e) => e['status'] == 'pending')
          .toList();
    } catch (_) {
      return [];
    }
  }

  static Future<void> _savePending(List<Map<String, dynamic>> writes) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_pendingKey, jsonEncode(writes));
  }

  static String _doseClientEventKey({
    required String profileId,
    required String medId,
    required String scheduledDate,
    required String scheduledTime,
    required String status,
  }) =>
      'dose_client_event_${profileId}_${medId}_${scheduledDate}_${scheduledTime}_$status';

  /// Stable client_event_id for one dose log. A retry of the same medicine,
  /// date, time, and status reuses the stored id so the backend replay stays
  /// idempotent.
  static Future<String> clientEventIdForDose({
    required String profileId,
    required String medId,
    required String scheduledDate,
    required String scheduledTime,
    required String status,
  }) async {
    final prefs = await SharedPreferences.getInstance();
    final key = _doseClientEventKey(
      profileId: profileId,
      medId: medId,
      scheduledDate: scheduledDate,
      scheduledTime: scheduledTime,
      status: status,
    );
    final existing = prefs.getString(key);
    if (existing != null && existing.isNotEmpty) return existing;
    final created = 'd${DateTime.now().microsecondsSinceEpoch}';
    await prefs.setString(key, created);
    return created;
  }

  static Future<void> queueDoseLog({
    required String profileId,
    required String medId,
    required String scheduledDate,
    required String scheduledTime,
    required String status,
    required String clientEventId,
  }) async {
    final pending = await pendingWrites();
    if (pending.any((w) => w['client_event_id'] == clientEventId)) return;
    pending.add({
      'kind': 'dose_event',
      'status': 'pending',
      'profile_id': profileId,
      'med_id': medId,
      'scheduled_date': scheduledDate,
      'scheduled_time': scheduledTime,
      'dose_status': status,
      'client_event_id': clientEventId,
      'queued_at': DateTime.now().toIso8601String(),
    });
    await _savePending(pending);
  }

  static Future<void> queueSos({
    required String clientEventId,
    String patientName = '',
    String alertId = '',
  }) async {
    final pending = await pendingWrites();
    if (pending.any((w) => w['client_event_id'] == clientEventId)) return;
    pending.add({
      'kind': 'sos',
      'status': 'pending',
      'sent': false,
      'patient_name': patientName,
      'alert_id': alertId,
      'client_event_id': clientEventId,
      'queued_at': DateTime.now().toIso8601String(),
    });
    await _savePending(pending);
  }

  static Future<void> acknowledgeWrite(String clientEventId) async {
    final prefs = await SharedPreferences.getInstance();
    final pending = await pendingWrites();
    pending.removeWhere((w) => w['client_event_id'] == clientEventId);
    await _savePending(pending);
    final acked = prefs.getStringList(_ackedKey) ?? <String>[];
    if (!acked.contains(clientEventId)) {
      acked.add(clientEventId);
      await prefs.setStringList(_ackedKey, acked);
    }
  }

  static Future<void> replayPending(
    Future<void> Function(Map<String, dynamic> write) send,
  ) async {
    final prefs = await SharedPreferences.getInstance();
    final acked = prefs.getStringList(_ackedKey) ?? <String>[];
    final pending = await pendingWrites();
    for (final write in pending) {
      final id = write['client_event_id'] as String? ?? '';
      if (id.isEmpty) continue;
      // A later offline retry can re-queue an id that was already acknowledged.
      // Skipping it without removing the write leaves that entry pending forever.
      if (acked.contains(id)) {
        await acknowledgeWrite(id);
        continue;
      }
      try {
        await send(write);
        await acknowledgeWrite(id);
      } on PermanentWriteRejection {
        await rejectWrite(id);
      }
    }
  }

  static Future<void> rejectWrite(String clientEventId) async {
    final pending = await pendingWrites();
    pending.removeWhere((w) => w['client_event_id'] == clientEventId);
    await _savePending(pending);
  }

  /// After the client learns of consent withdrawal or a revoke, cached health
  /// data is not shown. The next successful consent check can turn display back on.
  static Future<void> hideHealthCache() async {
    healthCacheVisible = false;
    healthCacheEpoch += 1;
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setBool(_hiddenKey, true);
    } catch (_) {}
  }

  static Future<void> showHealthCache({int? startedAtEpoch}) async {
    if (startedAtEpoch != null && startedAtEpoch != healthCacheEpoch) {
      return;
    }
    healthCacheVisible = true;
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setBool(_hiddenKey, false);
    } catch (_) {}
  }
}

/// A queued write the backend permanently refused. Later writes still replay.
class PermanentWriteRejection implements Exception {
  const PermanentWriteRejection();
}
