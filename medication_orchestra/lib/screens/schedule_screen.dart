import 'package:flutter/material.dart';
import 'package:dio/dio.dart';
import 'package:firebase_auth/firebase_auth.dart';
import 'package:intl/intl.dart';
import '../config/api_config.dart';
import '../services/fcm_service.dart';
import '../services/local_cache_service.dart';
import '../services/schedule_status.dart';
import '../theme/orchestra_theme.dart';

/// The daily dose timetable, produced by the deterministic solver in
/// `backend/services/clinical_engine.py` (`POST /api/v1/schedule/generate`) and
/// independently verified there before it is returned.
///
/// This screen shows three things it must never overstate: the timetable, the
/// doses the solver could *not* place safely, and whether the phone will really
/// remind the user at each time.
class ScheduleScreen extends StatefulWidget {
  /// The patient to schedule for. `'all'` asks the backend for a separate,
  /// independently verified schedule per patient.
  final String profileId;

  /// When true, render only the schedule body so the dose-schedule home can
  /// own the header, tools, and SOS bar.
  final bool embedded;

  /// Caregiver reads use the household schedule endpoint and never generate
  /// or log doses. Write tiers stay closed.
  final String? caregiverHouseholdId;
  final String? caregiverPatientId;

  const ScheduleScreen({
    super.key,
    required this.profileId,
    this.embedded = false,
    this.caregiverHouseholdId,
    this.caregiverPatientId,
  });

  bool get isCaregiverRead => (caregiverHouseholdId ?? '').isNotEmpty;

  @override
  State<ScheduleScreen> createState() => _ScheduleScreenState();
}

class _ScheduleScreenState extends State<ScheduleScreen> {
  final Dio _dio = Dio();

  bool _isLoading = true;
  String? _error;
  List<Map<String, dynamic>> _doseTimes = [];
  List<String> _safetyNotes = [];
  int _interactionCount = 0;

  /// How many OS-level dose reminders were scheduled. Zero while reminders are
  /// unsupported or permission was refused, which the UI must say out loud:
  /// "your dose times are shown here" is not the same promise as "your phone
  /// will remind you".
  int _remindersScheduled = 0;

  /// Medicines the solver could not place anywhere without breaking a required
  /// gap (one entry each, however many of their doses failed), and the solver's
  /// own status for the whole schedule. A timetable that silently omits a
  /// medicine is worse than no timetable, so both are rendered.
  List<Map<String, dynamic>> _unscheduled = [];
  String _scheduleStatus = '';

  /// Timestamp of the last successful data load (local or network).
  DateTime? _cachedAt;
  /// True when the displayed data came from the local SharedPreferences cache.
  bool _loadedFromLocal = false;

  /// Today's append-only dose log, keyed by med_id|HH:MM.
  final Map<String, String> _loggedStatus = {};

  @override
  void initState() {
    super.initState();
    _generateSchedule();
  }

  @override
  void didUpdateWidget(covariant ScheduleScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.profileId != widget.profileId ||
        oldWidget.caregiverPatientId != widget.caregiverPatientId) {
      _generateSchedule();
    }
  }

  Future<String?> _getAuthToken() async {
    try {
      final user = FirebaseAuth.instance.currentUser;
      if (user != null) return await user.getIdToken();
    } catch (_) {}
    return 'dev-token';
  }

  void _clearDisplayedSchedule() {
    _doseTimes = [];
    _safetyNotes = [];
    _unscheduled = [];
    _scheduleStatus = '';
    _interactionCount = 0;
    _cachedAt = null;
    _loadedFromLocal = false;
  }

  Future<void> _generateSchedule() async {
    setState(() {
      _isLoading = true;
      _error = null;
      // A linked-patient retry must not keep showing the last authorized
      // timetable while the next live read is still in flight.
      if (widget.isCaregiverRead) {
        _clearDisplayedSchedule();
      }
    });

    final pid   = widget.profileId;
    final today = DateFormat('yyyy-MM-dd').format(DateTime.now());

    if (widget.isCaregiverRead && (widget.caregiverPatientId ?? '').isEmpty) {
      if (mounted) {
        setState(() {
          _doseTimes = [];
          _scheduleStatus = '';
          _error = 'No linked patient is selected. A caregiver schedule stays hidden until a linked patient is chosen.';
          _isLoading = false;
        });
      }
      return;
    }

    // ── Step 1: Show local cache immediately (zero latency, works offline) ────
    // Linked-patient schedules stay hidden until the live read succeeds. A
    // cached timetable must not reappear after consent or membership is revoked.
    Map<String, dynamic>? localSchedule;
    DateTime? localTs;
    if (!widget.isCaregiverRead) {
      localSchedule = await LocalCacheService.loadSchedule(pid, today);
      localTs       = await LocalCacheService.loadScheduleCachedAt(pid, today);
      if (localSchedule != null && mounted) {
        _applyScheduleData(localSchedule, cachedAt: localTs, fromLocal: true);
      }
    }

    // ── Step 2: Fetch fresh schedule from backend ──────────────────────────
    try {
      final token    = await _getAuthToken();
      final cacheEpoch = LocalCacheService.healthCacheEpoch;
      late final Map<String, dynamic> schedule;
      var interactionCount = 0;

      if (widget.isCaregiverRead) {
        final response = await _dio.get(
          '${ApiConfig.baseUrl}/api/v1/households/${widget.caregiverHouseholdId}'
          '/patients/${widget.caregiverPatientId}/schedule',
          options: Options(
            headers: {'Authorization': 'Bearer $token'},
            receiveTimeout: const Duration(seconds: 30),
          ),
        );
        final data = response.data as Map<String, dynamic>;
        final schedules = (data['schedules'] as List<dynamic>?) ?? const [];
        final singleton = data['schedule'] as Map<String, dynamic>?;
        schedule = singleton ??
            (schedules.isEmpty
                ? <String, dynamic>{}
                : Map<String, dynamic>.from(schedules.first as Map));
      } else {
        final response = await _dio.post(
          '${ApiConfig.baseUrl}/api/v1/schedule/generate',
          queryParameters: {'profile_id': pid},
          options: Options(
            headers: {'Authorization': 'Bearer $token'},
            receiveTimeout: const Duration(seconds: 90),
          ),
        );

        final data = response.data as Map<String, dynamic>;
        // profile_id='all' returns one schedule per patient; the caller (this
        // screen) is scoped, so take the matching one and fall back to the only
        // schedule when the household has a single patient.
        final schedules = (data['schedules'] as List<dynamic>?) ?? const [];
        final singleton = data['schedule'] as Map<String, dynamic>?;
        schedule = singleton ??
            (schedules.isEmpty
                ? <String, dynamic>{}
                : Map<String, dynamic>.from(schedules.first as Map));
        interactionCount = (data['interaction_count'] as num?)?.toInt() ?? 0;
      }

      // ── Step 3: Persist fresh schedule to local cache ──────────────────
      // A linked-patient read must not unhide the signed-in patient's cache.
      if (!widget.isCaregiverRead) {
        await LocalCacheService.showHealthCache(startedAtEpoch: cacheEpoch);
      }
      await LocalCacheService.saveSchedule(pid, today, schedule);

      // The reminders are scheduled from the *verified* dose times the backend
      // just produced - never from a locally invented timetable. If nothing
      // could be scheduled the user is told, instead of assuming it happened.
      if (!widget.isCaregiverRead) {
        await _scheduleReminders(schedule);
        await _loadAdherence();
      }

      if (mounted) {
        _applyScheduleData(
          schedule,
          interactionCount: interactionCount,
          cachedAt: DateTime.now(),
          fromLocal: false,
        );
      }
    } on DioException catch (e) {
      final detail = e.response?.data?['detail']?.toString() ?? '';
      if (e.response?.statusCode == 403) {
        // A withdrawn linked-patient consent is not the signed-in patient's
        // own revoke. Hiding the global cache or cancelling reminders here
        // would erase that patient's medicines and dose alarms.
        if (!widget.isCaregiverRead) {
          await LocalCacheService.hideHealthCache();
          await FcmService.cancelDoseReminders();
        } else {
          await LocalCacheService.clearSchedule(pid, today);
        }
        if (mounted) {
          setState(() {
            _doseTimes = [];
            _scheduleStatus = '';
            _error = widget.isCaregiverRead
                ? 'Linked patient records stay hidden until consent and membership are approved.'
                : 'Cached medicines and schedules are hidden until consent or membership is restored.';
            _isLoading = false;
          });
        }
        return;
      }
      if (mounted && (widget.isCaregiverRead || localSchedule == null)) {
        setState(() {
          if (widget.isCaregiverRead) {
            _clearDisplayedSchedule();
          }
          _error = (detail.contains('RESOURCE_EXHAUSTED') ||
                  detail.contains('429') ||
                  e.response?.statusCode == 429)
              ? 'AI is busy generating your schedule. Please wait 30 seconds and try again.'
              : detail.isNotEmpty
                  ? detail
                  : 'Failed to generate schedule. Please try again.';
          _isLoading = false;
        });
      } else if (mounted) {
        setState(() => _isLoading = false);
      }
      debugPrint('[Schedule] Network error, using local cache: $e');
    } catch (e) {
      if (mounted && (widget.isCaregiverRead || localSchedule == null)) {
        setState(() {
          if (widget.isCaregiverRead) {
            _clearDisplayedSchedule();
          }
          _error     = 'Unexpected error: $e';
          _isLoading = false;
        });
      } else if (mounted) {
        setState(() => _isLoading = false);
      }
    }
  }

  Future<void> _loadAdherence() async {
    if (widget.profileId.isEmpty ||
        widget.profileId == 'all' ||
        widget.profileId == 'default') {
      return;
    }
    try {
      final token = await _getAuthToken();
      final response = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/profiles/${widget.profileId}/adherence',
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      final events = (response.data['events'] as List<dynamic>? ?? [])
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();
      final today = DateFormat('yyyy-MM-dd').format(DateTime.now());
      _loggedStatus.clear();
      for (final event in events) {
        if (event['scheduled_date']?.toString() != today) continue;
        final medId = event['med_id']?.toString() ?? '';
        final time = event['scheduled_time']?.toString() ?? '';
        final status = event['status']?.toString() ?? '';
        if (medId.isEmpty || time.isEmpty || status.isEmpty) continue;
        _loggedStatus['$medId|$time'] = status;
      }
    } catch (_) {
      // Adherence is additive display. A failed read must not invent taken.
    }
  }

  /// Ask the OS to remind the user at each verified dose time.
  Future<void> _scheduleReminders(
    Map<String, dynamic> schedule, {
    bool stale = false,
  }) async {
    final doseTimes = (schedule['dose_times'] as List<dynamic>?)
            ?.map((e) => Map<String, dynamic>.from(e as Map))
            .toList() ??
        const <Map<String, dynamic>>[];
    if (!shouldPlanDoseReminders(stale: stale, doseTimes: doseTimes)) {
      await FcmService.cancelDoseReminders();
      if (mounted) setState(() => _remindersScheduled = 0);
      return;
    }

    try {
      final count = await FcmService.scheduleDailyDoses(doseTimes);
      setState(() => _remindersScheduled = count);
    } catch (e) {
      debugPrint('[Schedule] Could not schedule reminders: $e');
      if (mounted) setState(() => _remindersScheduled = 0);
    }
  }

  /// Applies a schedule map to state. Extracted to avoid repeating the
  /// setState logic for both local-cache and network paths.
  void _applyScheduleData(
    Map<String, dynamic> schedule, {
    int interactionCount = 0,
    DateTime? cachedAt,
    bool fromLocal = false,
  }) {
    final rawDoseTimes = schedule['dose_times'] as List<dynamic>? ?? [];
    final rawNotes     = schedule['safety_notes'] as List<dynamic>? ?? [];
    final rawUnscheduled = schedule['unscheduled'] as List<dynamic>? ?? [];
    setState(() {
      _doseTimes = rawDoseTimes
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();
      _safetyNotes      = rawNotes.map((e) => e.toString()).toList();
      _unscheduled      = rawUnscheduled
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();
      _scheduleStatus   = scheduleStatusFromBackend(schedule);
      _interactionCount = interactionCount;
      _cachedAt         = cachedAt;
      _loadedFromLocal  = fromLocal;
      _isLoading        = false;
    });
  }

  Future<void> _logDose({
    required String medId,
    required String scheduledTime,
    required String status,
  }) async {
    if (medId.isEmpty ||
        widget.profileId == 'all' ||
        widget.profileId == 'default' ||
        widget.isCaregiverRead) {
      return;
    }
    final today = DateFormat('yyyy-MM-dd').format(DateTime.now());
    final clientEventId = await LocalCacheService.clientEventIdForDose(
      profileId: widget.profileId,
      medId: medId,
      scheduledDate: today,
      scheduledTime: scheduledTime,
      status: status,
    );
    try {
      final token = await _getAuthToken();
      await _dio.post(
        '${ApiConfig.baseUrl}/api/v1/dose-events',
        data: {
          'profile_id': widget.profileId,
          'med_id': medId,
          'scheduled_date': today,
          'scheduled_time': scheduledTime,
          'status': status,
          'client_event_id': clientEventId,
        },
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      if (!mounted) return;
      setState(() => _loggedStatus['$medId|$scheduledTime'] = status);
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('Dose logged as $status.')),
      );
    } on DioException catch (e) {
      if (e.response == null) {
        await LocalCacheService.queueDoseLog(
          profileId: widget.profileId,
          medId: medId,
          scheduledDate: today,
          scheduledTime: scheduledTime,
          status: status,
          clientEventId: clientEventId,
        );
        if (!mounted) return;
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
            content: Text('Dose log is pending. It will be sent when the phone reconnects.'),
          ),
        );
        return;
      }
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(
            e.response?.data?['detail']?.toString() ?? 'Could not log that dose.',
          ),
        ),
      );
    }
  }

  Future<void> _logSlot({
    required List<Map<String, dynamic>> meds,
    required String scheduledTime,
    required String status,
  }) async {
    for (final med in meds) {
      final medId = med['med_id']?.toString() ?? '';
      if (medId.isEmpty) continue;
      if (_loggedStatus['$medId|$scheduledTime'] == status) continue;
      await _logDose(
        medId: medId,
        scheduledTime: scheduledTime,
        status: status,
      );
    }
  }

  /// Formats a [DateTime] as "5 Jul, 2:34 PM" for the cache banner.
  String _formatCacheTime(DateTime dt) =>
      DateFormat('h:mm a').format(dt);

  String _displayTime(String raw) {
    final parts = raw.split(':');
    if (parts.length < 2) return raw;
    final hour = int.tryParse(parts[0]);
    final minute = int.tryParse(parts[1]);
    if (hour == null || minute == null) return raw;
    return DateFormat('h:mm a').format(DateTime(2026, 1, 1, hour, minute));
  }

  bool _isUpcoming(String raw) {
    final parts = raw.split(':');
    if (parts.length < 2) return false;
    final hour = int.tryParse(parts[0]);
    final minute = int.tryParse(parts[1]);
    if (hour == null || minute == null) return false;
    final now = DateTime.now();
    final slot = DateTime(now.year, now.month, now.day, hour, minute);
    return slot.isAfter(now);
  }

  String _slotStatus(String time, List<Map<String, dynamic>> meds) {
    if (meds.isEmpty) return _isUpcoming(time) ? 'upcoming' : 'pending';
    final statuses = meds
        .map((med) => _loggedStatus['${med['med_id']}|$time'])
        .whereType<String>()
        .toList();
    if (statuses.length == meds.length && statuses.every((s) => s == 'taken')) {
      return 'taken';
    }
    if (statuses.length == meds.length && statuses.every((s) => s == 'skipped')) {
      return 'skipped';
    }
    return _isUpcoming(time) ? 'upcoming' : 'pending';
  }

  @override
  Widget build(BuildContext context) {
    if (widget.embedded) {
      return _buildBody();
    }
    return Scaffold(
      backgroundColor: OrchestraTheme.canvas,
      appBar: AppBar(
        title: const Text('Dose Schedule'),
        actions: [
          IconButton(
            icon: const Icon(Icons.refresh),
            tooltip: 'Regenerate schedule',
            onPressed: _isLoading ? null : _generateSchedule,
          ),
        ],
      ),
      body: _buildBody(),
    );
  }

  Widget _buildBody() {
    if (_isLoading && _doseTimes.isEmpty && _error == null) {
      return const Padding(
        padding: EdgeInsets.symmetric(vertical: 48, horizontal: 32),
        child: Column(
          children: [
            CircularProgressIndicator(color: OrchestraTheme.forestButton),
            SizedBox(height: 20),
            Text(
              'Building your dose schedule…\n'
              'Every dose is checked for interactions and the gaps between them.',
              textAlign: TextAlign.center,
              style: TextStyle(fontSize: 16, color: OrchestraTheme.muted),
            ),
          ],
        ),
      );
    }

    if (_error != null) {
      return Padding(
        padding: const EdgeInsets.all(24),
        child: Column(
          children: [
            const Icon(Icons.error_outline, size: 56, color: Colors.red),
            const SizedBox(height: 16),
            Text(
              _error!,
              textAlign: TextAlign.center,
              style: const TextStyle(fontSize: 16),
            ),
            const SizedBox(height: 24),
            ElevatedButton.icon(
              key: const Key('schedule_retry_button'),
              onPressed: _generateSchedule,
              icon: const Icon(Icons.refresh),
              label: const Text('Try Again'),
            ),
          ],
        ),
      );
    }

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        _buildStatusBanner(),
        Padding(
          padding: const EdgeInsets.fromLTRB(24, 24, 24, 8),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const Text(
                "Today's Doses",
                style: TextStyle(
                  fontSize: 24,
                  fontWeight: FontWeight.w800,
                  color: OrchestraTheme.forest,
                ),
              ),
              const SizedBox(height: 16),
              if (_scheduleStatus.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(bottom: 12),
                  child: Row(
                    children: [
                      Icon(
                        _scheduleStatus == 'verified'
                            ? Icons.verified_outlined
                            : Icons.report_problem_outlined,
                        size: 18,
                        color: _scheduleStatus == 'verified'
                            ? OrchestraTheme.forestButton
                            : Colors.orange.shade800,
                      ),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text(
                          _scheduleStatus == 'verified'
                              ? 'Every dose was placed and re-checked'
                              : 'Schedule is $_scheduleStatus - see the notes below',
                          style: TextStyle(
                            fontSize: 14,
                            color: _scheduleStatus == 'verified'
                                ? OrchestraTheme.forestText
                                : Colors.orange.shade900,
                          ),
                        ),
                      ),
                    ],
                  ),
                ),
              if (_interactionCount > 0)
                _noteBox(
                  color: Colors.orange.shade50,
                  border: Colors.orange.shade300,
                  child: Text(
                    '$_interactionCount interaction(s) detected. Schedule has been adjusted for safety.',
                    style: TextStyle(color: Colors.orange.shade800, fontSize: 14),
                  ),
                ),
              if (_unscheduled.isNotEmpty)
                Container(
                  width: double.infinity,
                  key: const Key('unscheduled_banner'),
                  margin: const EdgeInsets.only(bottom: 12),
                  padding: const EdgeInsets.all(14),
                  decoration: BoxDecoration(
                    color: Colors.red.shade50,
                    borderRadius: BorderRadius.circular(16),
                    border: Border.all(color: Colors.red.shade300),
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        '${_unscheduled.length} medicine(s) could not be placed safely',
                        style: TextStyle(
                          fontWeight: FontWeight.w700,
                          color: Colors.red.shade900,
                          fontSize: 15,
                        ),
                      ),
                      const SizedBox(height: 6),
                      ..._unscheduled.map((entry) {
                        final name = entry['med_name']?.toString() ?? 'A medicine';
                        final reason = entry['reason']?.toString() ?? '';
                        return Padding(
                          padding: const EdgeInsets.only(top: 2),
                          child: Text(
                            reason == 'no_safe_slot_available'
                                ? '$name - no time of day could keep it far enough from '
                                    'the other medicines. Ask your doctor or pharmacist.'
                                : '$name - $reason',
                            style: TextStyle(fontSize: 14, color: Colors.red.shade900),
                          ),
                        );
                      }),
                    ],
                  ),
                ),
              if (!widget.isCaregiverRead)
                Container(
                  width: double.infinity,
                  margin: const EdgeInsets.only(bottom: 16),
                  padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
                  decoration: BoxDecoration(
                    color: _remindersScheduled > 0
                        ? OrchestraTheme.forestSoft
                        : Colors.orange.shade50,
                    borderRadius: BorderRadius.circular(16),
                  ),
                  child: Text(
                    _remindersScheduled > 0
                        ? 'Reminders set for $_remindersScheduled dose time(s) on this phone.'
                        : 'Reminders are not set on this phone - allow notifications to be '
                            'reminded at these times.',
                    style: TextStyle(
                      fontSize: 14,
                      color: _remindersScheduled > 0
                          ? OrchestraTheme.forest
                          : Colors.orange.shade900,
                    ),
                  ),
                ),
              if (_doseTimes.isEmpty)
                Padding(
                  padding: const EdgeInsets.symmetric(vertical: 24),
                  child: Column(
                    children: [
                      const Text(
                        'No schedule generated yet.\nScan your medications first, then come back here.',
                        textAlign: TextAlign.center,
                        style: TextStyle(fontSize: 16, color: OrchestraTheme.muted),
                      ),
                      const SizedBox(height: 16),
                      OutlinedButton.icon(
                        onPressed: _generateSchedule,
                        icon: const Icon(Icons.refresh),
                        label: const Text('Try Again'),
                      ),
                    ],
                  ),
                )
              else
                ..._doseTimes.asMap().entries.map((entry) {
                  return _buildDoseTimeCard(entry.key, entry.value);
                }),
              if (_safetyNotes.isNotEmpty) ...[
                const SizedBox(height: 8),
                ExpansionTile(
                  key: const Key('safety_notes_tile'),
                  title: const Text(
                    'Safety Notes',
                    style: TextStyle(fontWeight: FontWeight.w600),
                  ),
                  leading: const Icon(Icons.info_outline, color: OrchestraTheme.forestButton),
                  children: _safetyNotes
                      .map((note) => Padding(
                            padding: const EdgeInsets.fromLTRB(16, 4, 16, 8),
                            child: Row(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                const Text('• ',
                                    style: TextStyle(
                                        color: OrchestraTheme.forestButton,
                                        fontWeight: FontWeight.bold)),
                                Expanded(child: Text(note)),
                              ],
                            ),
                          ))
                      .toList(),
                ),
              ],
            ],
          ),
        ),
      ],
    );
  }

  Widget _noteBox({
    required Color color,
    required Color border,
    required Widget child,
  }) {
    return Container(
      width: double.infinity,
      margin: const EdgeInsets.only(bottom: 12),
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: color,
        borderRadius: BorderRadius.circular(16),
        border: Border.all(color: border),
      ),
      child: child,
    );
  }

  Widget _buildStatusBanner() {
    final offline = _loadedFromLocal;
    final text = _cachedAt == null
        ? (offline ? 'Showing cached schedule' : 'Schedule not updated yet')
        : offline
            ? 'Showing cached schedule from ${_formatCacheTime(_cachedAt!)}'
            : 'Updated today at ${_formatCacheTime(_cachedAt!)}';
    return Container(
      width: double.infinity,
      padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 12),
      decoration: BoxDecoration(
        color: offline ? Colors.orange.shade50 : OrchestraTheme.forestSoft,
        border: Border(
          bottom: BorderSide(
            color: offline ? Colors.orange.shade100 : OrchestraTheme.forestBanner,
          ),
        ),
      ),
      child: Row(
        children: [
          Icon(
            offline ? Icons.wifi_off : Icons.check_circle_outline,
            color: offline ? Colors.orange.shade800 : OrchestraTheme.forestButton,
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Text(
              text,
              style: TextStyle(
                fontSize: 16,
                fontWeight: FontWeight.w500,
                color: offline ? Colors.orange.shade900 : OrchestraTheme.forestText,
              ),
            ),
          ),
          IconButton(
            key: const Key('schedule_refresh_button'),
            onPressed: _isLoading ? null : _generateSchedule,
            icon: Icon(
              Icons.refresh,
              color: offline ? Colors.orange.shade800 : OrchestraTheme.forestButton,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildDoseTimeCard(int index, Map<String, dynamic> doseTime) {
    final time = doseTime['time']?.toString() ?? '';
    final label = doseTime['label']?.toString() ?? 'Dose at $time';
    final meds = (doseTime['medications'] as List<dynamic>? ?? [])
        .map((e) => Map<String, dynamic>.from(e as Map))
        .toList();
    final status = _slotStatus(time, meds);
    final upcoming = status == 'upcoming';
    final canLog = !widget.isCaregiverRead &&
        widget.profileId != 'all' &&
        widget.profileId != 'default' &&
        (status == 'pending' || status == 'upcoming');

    Color chipBg;
    Color chipFg;
    String chipLabel;
    switch (status) {
      case 'taken':
        chipBg = OrchestraTheme.forestSoft;
        chipFg = OrchestraTheme.forest;
        chipLabel = 'TAKEN';
      case 'skipped':
        chipBg = OrchestraTheme.upcomingBg;
        chipFg = OrchestraTheme.upcomingFg;
        chipLabel = 'SKIPPED';
      case 'upcoming':
        chipBg = OrchestraTheme.upcomingBg;
        chipFg = OrchestraTheme.upcomingFg;
        chipLabel = 'UPCOMING';
      case 'pending':
        chipBg = OrchestraTheme.pendingBg;
        chipFg = OrchestraTheme.pendingFg;
        chipLabel = 'PENDING';
      default:
        chipBg = OrchestraTheme.upcomingBg;
        chipFg = OrchestraTheme.upcomingFg;
        chipLabel = status.toUpperCase();
    }

    return Opacity(
      opacity: upcoming ? 0.7 : 1,
      child: Container(
        key: Key('dose_time_card_$index'),
        margin: const EdgeInsets.only(bottom: 20),
        padding: const EdgeInsets.all(24),
        decoration: BoxDecoration(
          color: Colors.white,
          borderRadius: BorderRadius.circular(24),
          border: Border.all(color: OrchestraTheme.line),
          boxShadow: const [
            BoxShadow(
              color: Color(0x0A0F172A),
              blurRadius: 8,
              offset: Offset(0, 1),
            ),
          ],
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        _displayTime(time),
                        style: const TextStyle(
                          fontSize: 24,
                          fontWeight: FontWeight.w800,
                          color: OrchestraTheme.ink,
                        ),
                      ),
                      const SizedBox(height: 4),
                      Text(
                        label,
                        style: const TextStyle(
                          fontSize: 16,
                          color: OrchestraTheme.muted,
                        ),
                      ),
                    ],
                  ),
                ),
                Container(
                  padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 6),
                  decoration: BoxDecoration(
                    color: chipBg,
                    borderRadius: BorderRadius.circular(999),
                  ),
                  child: Text(
                    chipLabel,
                    style: TextStyle(
                      fontSize: 12,
                      fontWeight: FontWeight.w800,
                      letterSpacing: 0.6,
                      color: chipFg,
                    ),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 20),
            ...meds.map((med) {
              final medName = med['med_name']?.toString() ?? '';
              final dose = med['dose']?.toString() ?? '';
              final instruction = med['instruction']?.toString() ?? '';
              final warning = med['interaction_warning']?.toString();
              return Padding(
                padding: const EdgeInsets.only(bottom: 16),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Container(
                      width: 12,
                      height: 12,
                      margin: const EdgeInsets.only(top: 8),
                      decoration: BoxDecoration(
                        color: upcoming
                            ? const Color(0xFFCBD5E1)
                            : const Color(0xFF10B981),
                        shape: BoxShape.circle,
                      ),
                    ),
                    const SizedBox(width: 14),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            medName,
                            style: const TextStyle(
                              fontSize: 20,
                              fontWeight: FontWeight.w800,
                              color: OrchestraTheme.ink,
                            ),
                          ),
                          if (dose.isNotEmpty || instruction.isNotEmpty)
                            Text(
                              [dose, instruction]
                                  .where((part) => part.isNotEmpty)
                                  .join(' • '),
                              style: const TextStyle(
                                fontSize: 16,
                                color: Color(0xFF475569),
                              ),
                            ),
                          if (warning != null && warning.isNotEmpty)
                            Padding(
                              padding: const EdgeInsets.only(top: 6),
                              child: Text(
                                warning,
                                style: TextStyle(
                                  fontSize: 13,
                                  color: Colors.orange.shade800,
                                ),
                              ),
                            ),
                        ],
                      ),
                    ),
                  ],
                ),
              );
            }),
            if (canLog) ...[
              const SizedBox(height: 8),
              Row(
                children: [
                  Expanded(
                    child: ElevatedButton(
                      key: Key('dose_taken_slot_$time'),
                      onPressed: () => _logSlot(
                        meds: meds,
                        scheduledTime: time,
                        status: 'taken',
                      ),
                      style: ElevatedButton.styleFrom(
                        backgroundColor: OrchestraTheme.forestButton,
                        foregroundColor: Colors.white,
                        padding: const EdgeInsets.symmetric(vertical: 16),
                        shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(16),
                        ),
                        textStyle: const TextStyle(
                          fontSize: 20,
                          fontWeight: FontWeight.w800,
                        ),
                      ),
                      child: const Text('Log as Taken'),
                    ),
                  ),
                  const SizedBox(width: 12),
                  ElevatedButton(
                    key: Key('dose_skipped_slot_$time'),
                    onPressed: () => _logSlot(
                      meds: meds,
                      scheduledTime: time,
                      status: 'skipped',
                    ),
                    style: ElevatedButton.styleFrom(
                      backgroundColor: const Color(0xFFF1F5F9),
                      foregroundColor: const Color(0xFF475569),
                      elevation: 0,
                      padding: const EdgeInsets.symmetric(
                        horizontal: 22,
                        vertical: 16,
                      ),
                      shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(16),
                      ),
                      textStyle: const TextStyle(
                        fontSize: 20,
                        fontWeight: FontWeight.w800,
                      ),
                    ),
                    child: const Text('Skip'),
                  ),
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }
}
