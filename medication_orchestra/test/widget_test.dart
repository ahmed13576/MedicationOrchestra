import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:medication_orchestra/screens/login_screen.dart';
import 'package:medication_orchestra/services/local_cache_service.dart';
import 'package:medication_orchestra/services/schedule_status.dart';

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
}
