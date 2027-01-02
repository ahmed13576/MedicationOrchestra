import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:medication_orchestra/screens/login_screen.dart';
import 'package:medication_orchestra/services/local_cache_service.dart';
import 'package:medication_orchestra/services/schedule_status.dart';
import 'package:medication_orchestra/widgets/dose_home_view.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// Widget tests run without Firebase: LoginScreen only touches FirebaseAuth when
/// a button is pressed, so it can be pumped as-is.
///
/// The previous version of this file pumped the whole app, whose root widget
/// immediately reaches for FirebaseAuth.instance. That throws with no Firebase
/// app configured, so the test could not pass in a clean CI checkout.
void main() {
  testWidgets('LoginScreen renders its sign-in affordances', (tester) async {
    await tester.pumpWidget(const MaterialApp(home: LoginScreen()));
    await tester.pump();

    expect(find.textContaining('Medication Orchestra'), findsWidgets);
    expect(find.byType(TextFormField), findsNWidgets(2));
    expect(find.text('Continue as Guest'), findsOneWidget);
  });

  testWidgets('LoginScreen exposes a guest path without leaving the screen',
      (tester) async {
    await tester.pumpWidget(const MaterialApp(home: LoginScreen()));
    await tester.pump();

    // The guest path exists and is tappable; the tap itself needs Firebase,
    // which is why it is not exercised here.
    expect(find.text('Continue as Guest'), findsOneWidget);
    expect(tester.widget<OutlinedButton>(find.ancestor(
      of: find.text('Continue as Guest'),
      matching: find.byType(OutlinedButton),
    )).onPressed, isNotNull);
  });

  test('schedule screen displays backend status and never invents verified', () {
    expect(
      scheduleStatusFromBackend({'schedule_status': 'partial', 'dose_times': []}),
      'partial',
    );
    expect(
      scheduleStatusFromBackend({'schedule_status': 'verified', 'dose_times': []}),
      'verified',
    );
    expect(scheduleStatusFromBackend(null), isNot('verified'));

    final screen = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(screen.contains('scheduleStatusFromBackend'), isTrue);
    expect(screen.contains("_scheduleStatus = 'verified'"), isFalse);
    expect(screen.contains('_scheduleStatus = "verified"'), isFalse);
  });

  test('stale or empty dose times cancel reminders instead of planning them', () {
    expect(
      shouldPlanDoseReminders(stale: true, doseTimes: [
        {'time': '08:00'},
      ]),
      isFalse,
    );
    expect(shouldPlanDoseReminders(stale: false, doseTimes: []), isFalse);
    expect(
      shouldPlanDoseReminders(stale: false, doseTimes: [
        {'time': '07:00'},
      ]),
      isTrue,
    );

    final screen = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(screen.contains('cancelDoseReminders'), isTrue);
    expect(screen.contains('shouldPlanDoseReminders'), isTrue);
  });

  test('cache miss is empty and not verified', () {
    final cached = LocalCacheService.emptyMiss();
    expect(cached.scheduleStatus, isNot('verified'));
    expect(cached.medications, isEmpty);
  });

  test('queued dose log stays pending until backend ack', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.queueDoseLog(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '22:00',
      status: 'taken',
      clientEventId: 'evt-offline-1',
    );
    final pending = await LocalCacheService.pendingWrites();
    expect(pending, hasLength(1));
    expect(pending.first['status'], 'pending');
    expect(pending.first['scheduled_date'], '2026-12-28');
    expect(pending.first['client_event_id'], 'evt-offline-1');

    await LocalCacheService.acknowledgeWrite('evt-offline-1');
    expect(await LocalCacheService.pendingWrites(), isEmpty);
  });

  test('reconnect replay of a dose log is idempotent', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.queueDoseLog(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '08:00',
      status: 'taken',
      clientEventId: 'evt-replay',
    );
    final sent = <String>[];
    Future<void> send(Map<String, dynamic> write) async {
      sent.add(write['client_event_id'] as String);
    }

    await LocalCacheService.replayPending(send);
    await LocalCacheService.replayPending(send);
    expect(sent, ['evt-replay']);
    expect(await LocalCacheService.pendingWrites(), isEmpty);
  });

  test('queued SOS stays pending and unsent until backend ack', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.queueSos(
      clientEventId: 'sos-offline-1',
      patientName: 'Dad',
    );
    final pending = await LocalCacheService.pendingWrites();
    expect(pending.single['kind'], 'sos');
    expect(pending.single['status'], 'pending');
    expect(pending.single['sent'], isNot(true));

    await LocalCacheService.acknowledgeWrite('sos-offline-1');
    expect(await LocalCacheService.pendingWrites(), isEmpty);
  });

  test('queued dose log keeps the scheduled_date recorded at log time', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.queueDoseLog(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '22:00',
      status: 'skipped',
      clientEventId: 'evt-midnight',
    );
    final pending = await LocalCacheService.pendingWrites();
    expect(pending.single['scheduled_date'], '2026-12-28');
  });

  test('cached health data is hidden after consent withdrawal or revoke', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.saveMedications(
      'p1',
      [
        {'id': 'm1', 'brand_name': 'Dolo 650'},
      ],
      coverage: {'coverage_percent': 100.0},
    );
    expect(await LocalCacheService.loadMedications('p1'), isNotEmpty);

    await LocalCacheService.hideHealthCache();
    expect(LocalCacheService.healthCacheVisible, isFalse);
    expect(await LocalCacheService.loadMedications('p1'), isEmpty);
    expect(await LocalCacheService.loadSchedule('p1', '2026-12-28'), isNull);
    expect(await LocalCacheService.loadInteractions('p1'), isNull);
  });

  test('health cache is shown again after a later successful consent check', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.saveMedications(
      'p1',
      [
        {'id': 'm1', 'brand_name': 'Dolo 650'},
      ],
    );
    await LocalCacheService.hideHealthCache();
    expect(await LocalCacheService.loadMedications('p1'), isEmpty);

    await LocalCacheService.showHealthCache();
    expect(LocalCacheService.healthCacheVisible, isTrue);
    expect(await LocalCacheService.loadMedications('p1'), isNotEmpty);
  });

  test('schedule screen does not cancel reminders merely because cache is shown', () {
    final screen = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(screen.contains('fromLocal: true'), isTrue);
    expect(
      screen.contains('await FcmService.cancelDoseReminders();\n    }'),
      isFalse,
    );
  });

  test('SOS and dose log flows queue pending writes and replay them', () {
    final home = File('lib/screens/home_screen.dart').readAsStringSync();
    final schedule = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(home.contains('queueSos'), isTrue);
    expect(home.contains('replayPending'), isTrue);
    expect(schedule.contains('queueDoseLog'), isTrue);
  });

  test('medicine list screen reads and writes the medication cache', () {
    final screen = File('lib/screens/medications_screen.dart').readAsStringSync();
    expect(screen.contains('saveMedications'), isTrue);
    expect(screen.contains('loadMedications'), isTrue);
  });

  test('family screen lists approved caregivers rather than old SOS contacts', () {
    final screen = File('lib/screens/family_screen.dart').readAsStringSync();
    expect(screen.contains('/api/v1/family'), isFalse);
    expect(screen.contains('/api/v1/households/current'), isTrue);
    expect(screen.contains('Approve'), isTrue);
  });

  test('replay keeps queued writes after a recoverable 401 or 403', () {
    final source = File('lib/screens/home_screen.dart').readAsStringSync();
    expect(source.contains('code == 401 || code == 403'), isTrue);
    expect(
      source.contains('code >= 400 && code < 500 && code != 408 && code != 429'),
      isFalse,
    );
  });

  test('a recoverable replay error keeps the queued write pending', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.queueDoseLog(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '08:00',
      status: 'taken',
      clientEventId: 'evt-auth',
    );
    try {
      await LocalCacheService.replayPending((write) async {
        throw Exception('401');
      });
    } catch (_) {}
    final pending = await LocalCacheService.pendingWrites();
    expect(pending.map((w) => w['client_event_id']), ['evt-auth']);
  });

  test('a permanently rejected replay does not block a later SOS', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.queueDoseLog(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '08:00',
      status: 'taken',
      clientEventId: 'evt-rejected',
    );
    await LocalCacheService.queueSos(
      clientEventId: 'sos-after-reject',
      patientName: 'Dad',
    );
    final sent = <String>[];
    await LocalCacheService.replayPending((write) async {
      final id = write['client_event_id'] as String;
      if (id == 'evt-rejected') {
        throw const PermanentWriteRejection();
      }
      sent.add(id);
    });
    expect(sent, ['sos-after-reject']);
    final pending = await LocalCacheService.pendingWrites();
    expect(pending, isEmpty);
  });

  test('a late successful fetch cannot unhide cache after a 403 hide', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.saveMedications(
      'p1',
      [
        {'id': 'm1', 'brand_name': 'Dolo 650'},
      ],
    );
    final started = LocalCacheService.healthCacheEpoch;
    await LocalCacheService.hideHealthCache();
    await LocalCacheService.showHealthCache(startedAtEpoch: started);
    expect(LocalCacheService.healthCacheVisible, isFalse);
    expect(await LocalCacheService.loadMedications('p1'), isEmpty);

    final screens = [
      File('lib/screens/medications_screen.dart').readAsStringSync(),
      File('lib/screens/schedule_screen.dart').readAsStringSync(),
      File('lib/screens/interactions_screen.dart').readAsStringSync(),
    ];
    for (final screen in screens) {
      expect(screen.contains('healthCacheEpoch'), isTrue);
      expect(screen.contains('startedAtEpoch'), isTrue);
    }
  });

  testWidgets('approved dose-schedule home shows caring-for header, tools, and SOS',
      (tester) async {
    await tester.pumpWidget(
      MaterialApp(
        home: DoseHomeView(
          profileName: 'Default',
          onSelectProfile: () {},
          onOpenFamily: () {},
          scheduleBody: const Padding(
            padding: EdgeInsets.all(24),
            child: Text("Today's Doses"),
          ),
          onScan: () {},
          onLedger: () {},
          onInteractions: () {},
          onFamilyTool: () {},
          onSos: () {},
        ),
      ),
    );
    await tester.pump();

    expect(find.text('Caring for'), findsOneWidget);
    expect(find.text('Default'), findsOneWidget);
    expect(find.text("Today's Doses"), findsOneWidget);
    expect(find.text('Scan Meds'), findsOneWidget);
    expect(find.text('Ledger'), findsOneWidget);
    expect(find.text('Interactions'), findsOneWidget);
    expect(find.text('Family'), findsOneWidget);
    expect(find.text('EMERGENCY SOS'), findsOneWidget);
    expect(find.textContaining('DISCLAIMER:'), findsOneWidget);
  });

  test('home and caregiver views keep fail-closed household reads', () {
    final home = File('lib/screens/home_screen.dart').readAsStringSync();
    final caregiver = File('lib/screens/caregiver_home_screen.dart').readAsStringSync();
    final inbox = File('lib/screens/inbox_screen.dart').readAsStringSync();
    final schedule = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(home.contains("role']?.toString() == 'caregiver'"), isTrue);
    expect(caregiver.contains('/patients/'), isTrue);
    expect(caregiver.contains('dose-events'), isFalse);
    expect(inbox.contains('/api/v1/sos/inbox'), isTrue);
    expect(schedule.contains('scheduleStatusFromBackend'), isTrue);
    expect(schedule.contains("_scheduleStatus = 'verified'"), isFalse);
  });

  test('switching linked patients clears the previous records and ignores stale loads', () {
    final caregiver =
        File('lib/screens/caregiver_home_screen.dart').readAsStringSync();
    expect(caregiver.contains('_clearPatientRecords'), isTrue);
    expect(caregiver.contains('_recordsEpoch'), isTrue);
    expect(caregiver.contains('/api/v1/households'), isTrue);
    expect(caregiver.contains('/households/current'), isFalse);
  });

  test('an empty linked-patient list does not generate the caregiver schedule', () {
    final caregiver =
        File('lib/screens/caregiver_home_screen.dart').readAsStringSync();
    final schedule = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(
      caregiver.contains('does not show the caregiver'),
      isTrue,
    );
    expect(caregiver.contains('hasLinkedPatient'), isTrue);
    expect(
      schedule.contains("(caregiverHouseholdId ?? '').isNotEmpty"),
      isTrue,
    );
    expect(
      schedule.contains(
        'No linked patient is selected. A caregiver schedule stays hidden until a linked patient is chosen.',
      ),
      isTrue,
    );
  });

  test('home routing reads every household membership, not only current', () {
    final home = File('lib/screens/home_screen.dart').readAsStringSync();
    expect(home.contains('/api/v1/households'), isTrue);
    expect(home.contains('_hasLinkedPatients'), isTrue);
    expect(home.contains('linked_patients_tile'), isTrue);
  });

  test('upcoming unlogged doses can still be logged', () {
    final schedule = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(
      schedule.contains("status == 'pending' || status == 'upcoming'"),
      isTrue,
    );
  });

  test('slot retries reuse a stable dose client_event_id', () async {
    SharedPreferences.setMockInitialValues({});
    final first = await LocalCacheService.clientEventIdForDose(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '08:00',
      status: 'taken',
    );
    final second = await LocalCacheService.clientEventIdForDose(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '08:00',
      status: 'taken',
    );
    expect(second, first);
    final skipped = await LocalCacheService.clientEventIdForDose(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '08:00',
      status: 'skipped',
    );
    expect(skipped, isNot(first));
    final schedule = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(schedule.contains('clientEventIdForDose'), isTrue);
    expect(
      schedule.contains("_loggedStatus['\$medId|\$scheduledTime'] == status"),
      isTrue,
    );
  });

  test('sender inbox uses caregiver review rather than the sender receipt', () {
    final inbox = File('lib/screens/inbox_screen.dart').readAsStringSync();
    expect(inbox.contains('caregiver_opened_at'), isTrue);
    expect(inbox.contains('has_receipt'), isTrue);
    expect(inbox.contains('Waiting for a caregiver to open this.'), isTrue);
  });

  testWidgets('SOS bar stays above the bottom safe area', (tester) async {
    tester.view.physicalSize = const Size(390, 844);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    await tester.pumpWidget(
      MaterialApp(
        home: MediaQuery(
          data: const MediaQueryData(
            size: Size(390, 844),
            padding: EdgeInsets.only(bottom: 34),
          ),
          child: DoseHomeView(
            profileName: 'Default',
            onSelectProfile: () {},
            onOpenFamily: () {},
            scheduleBody: const SizedBox.shrink(),
            onScan: () {},
            onLedger: () {},
            onInteractions: () {},
            onFamilyTool: () {},
            onSos: () {},
          ),
        ),
      ),
    );
    await tester.pump();

    final sos = tester.getRect(find.byKey(const Key('sos_fab')));
    expect(sos.bottom, lessThanOrEqualTo(844 - 34));
  });

  testWidgets('tool tiles do not overflow on a narrow phone', (tester) async {
    tester.view.physicalSize = const Size(320, 640);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    await tester.pumpWidget(
      MaterialApp(
        home: MediaQuery(
          data: const MediaQueryData(size: Size(320, 640)),
          child: DoseHomeView(
            profileName: 'Default',
            onSelectProfile: () {},
            onOpenFamily: () {},
            scheduleBody: const SizedBox.shrink(),
            onScan: () {},
            onLedger: () {},
            onInteractions: () {},
            onFamilyTool: () {},
            onSos: () {},
          ),
        ),
      ),
    );
    await tester.pump();

    expect(tester.takeException(), isNull);
    expect(find.text('Scan Meds'), findsOneWidget);
    expect(find.text('Ledger'), findsOneWidget);
    expect(find.text('Interactions'), findsOneWidget);
    expect(find.text('Family'), findsOneWidget);
  });

  test('a linked-patient schedule 403 does not hide own cache or cancel reminders', () {
    final schedule = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(schedule.contains('if (!widget.isCaregiverRead)'), isTrue);
    expect(
      schedule.contains(
        'Linked patient records stay hidden until consent and membership are approved.',
      ),
      isTrue,
    );
    final caregiverBlock = schedule.split('if (e.response?.statusCode == 403)').last;
    expect(
      caregiverBlock.contains('if (!widget.isCaregiverRead)'),
      isTrue,
    );
    expect(
      caregiverBlock.indexOf('if (!widget.isCaregiverRead)'),
      lessThan(caregiverBlock.indexOf('hideHealthCache')),
    );
    expect(
      caregiverBlock.indexOf('if (!widget.isCaregiverRead)'),
      lessThan(caregiverBlock.indexOf('cancelDoseReminders')),
    );
  });

  test('replaying an already acknowledged dose id clears the queued write', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.queueDoseLog(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '08:00',
      status: 'taken',
      clientEventId: 'evt-acked-retry',
    );
    final sent = <String>[];
    await LocalCacheService.replayPending((write) async {
      sent.add(write['client_event_id'] as String);
    });
    expect(sent, ['evt-acked-retry']);
    expect(await LocalCacheService.pendingWrites(), isEmpty);

    await LocalCacheService.queueDoseLog(
      profileId: 'p1',
      medId: 'm1',
      scheduledDate: '2026-12-28',
      scheduledTime: '08:00',
      status: 'taken',
      clientEventId: 'evt-acked-retry',
    );
    expect(await LocalCacheService.pendingWrites(), hasLength(1));

    await LocalCacheService.replayPending((write) async {
      sent.add(write['client_event_id'] as String);
    });
    expect(sent, ['evt-acked-retry']);
    expect(await LocalCacheService.pendingWrites(), isEmpty);
  });

  test('a failed linked-patient load can be retried without recreating the screen', () {
    final caregiver =
        File('lib/screens/caregiver_home_screen.dart').readAsStringSync();
    expect(caregiver.contains('if (id.isEmpty || id == _patientId) return;'), isFalse);
    expect(caregiver.contains('caregiver_record_retry_button'), isTrue);
    expect(caregiver.contains('_loadPatientRecords'), isTrue);
  });

  test('a revoked linked schedule is dropped without hiding the patient cache', () async {
    SharedPreferences.setMockInitialValues({});
    await LocalCacheService.saveMedications(
      'p1',
      [
        {'id': 'm1', 'brand_name': 'Dolo 650'},
      ],
    );
    await LocalCacheService.saveSchedule(
      'caregiver-patient-1',
      '2026-12-28',
      {
        'schedule_status': 'verified',
        'dose_times': [
          {'time': '08:00'},
        ],
      },
    );
    expect(
      await LocalCacheService.loadSchedule('caregiver-patient-1', '2026-12-28'),
      isNotNull,
    );

    await LocalCacheService.clearSchedule('caregiver-patient-1', '2026-12-28');
    expect(
      await LocalCacheService.loadSchedule('caregiver-patient-1', '2026-12-28'),
      isNull,
    );
    expect(LocalCacheService.healthCacheVisible, isTrue);
    expect(await LocalCacheService.loadMedications('p1'), isNotEmpty);

    final schedule = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(schedule.contains('clearSchedule'), isTrue);
    expect(schedule.contains('if (!widget.isCaregiverRead)'), isTrue);
    final caregiverLoad = schedule.split('Linked-patient schedules stay hidden').last;
    expect(caregiverLoad.contains('loadSchedule'), isTrue);
    expect(
      schedule.contains('if (!widget.isCaregiverRead) {\n      localSchedule'),
      isTrue,
    );
  });

  test('a failed linked-patient retry does not redisplay the previous timetable', () {
    final schedule = File('lib/screens/schedule_screen.dart').readAsStringSync();
    expect(schedule.contains('_clearDisplayedSchedule'), isTrue);
    expect(
      schedule.contains('if (widget.isCaregiverRead) {\n        _clearDisplayedSchedule();'),
      isTrue,
    );
    expect(
      schedule.contains('widget.isCaregiverRead || localSchedule == null'),
      isTrue,
    );
    final generate = schedule.split('Future<void> _generateSchedule()').last;
    expect(
      generate.indexOf('_clearDisplayedSchedule'),
      lessThan(generate.indexOf('loadSchedule')),
    );
  });
}
