import 'package:flutter/material.dart';
import 'package:firebase_auth/firebase_auth.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:dio/dio.dart';
import '../config/api_config.dart';
import '../services/fcm_service.dart';
import '../services/local_cache_service.dart';
import '../theme/orchestra_theme.dart';
import '../widgets/dose_home_view.dart';
import 'about_screen.dart';
import 'camera_screen.dart';
import 'caregiver_home_screen.dart';
import 'family_screen.dart';
import 'inbox_screen.dart';
import 'interactions_screen.dart';
import 'medications_screen.dart';
import 'schedule_screen.dart';
import 'settings_screen.dart';

class HomeScreen extends StatefulWidget {
  const HomeScreen({super.key});

  @override
  State<HomeScreen> createState() => _HomeScreenState();
}

class _HomeScreenState extends State<HomeScreen> {
  final Dio _dio = Dio();

  // Active profile — persisted in shared_preferences across app restarts.
  // Defaults to 'default' so the existing confirm flow keeps working.
  String _activeProfileId = 'default';
  String _activeProfileName = 'Default';

  // All household profiles fetched from the backend
  List<Map<String, dynamic>> _profiles = [];

  bool _checkingRole = true;
  bool _isCaregiver = false;
  bool _hasLinkedPatients = false;

  @override
  void initState() {
    super.initState();
    _loadActiveProfile();
    _loadProfiles().then((_) => _ensureDefaultProfile());
    _resolveHouseholdRole();
    // Initialize FCM — fire and forget, never blocks the UI
    FcmService.initialize(_dio, ApiConfig.baseUrl);
    _replayPendingWrites();
  }

  Future<void> _replayPendingWrites() async {
    try {
      final token = await _getAuthToken();
      await LocalCacheService.replayPending((write) async {
        final kind = write['kind']?.toString() ?? '';
        try {
          if (kind == 'sos') {
            await _dio.post(
              '${ApiConfig.baseUrl}/api/v1/sos/alert',
              data: {
                'alert_id': write['alert_id'] ?? '',
                'patient_name': write['patient_name'] ?? '',
                'client_event_id': write['client_event_id'] ?? '',
              },
              options: Options(headers: {'Authorization': 'Bearer $token'}),
            );
            return;
          }
          if (kind == 'dose_event') {
            await _dio.post(
              '${ApiConfig.baseUrl}/api/v1/dose-events',
              data: {
                'profile_id': write['profile_id'],
                'med_id': write['med_id'],
                'scheduled_date': write['scheduled_date'],
                'scheduled_time': write['scheduled_time'],
                'status': write['dose_status'],
                'client_event_id': write['client_event_id'],
              },
              options: Options(headers: {'Authorization': 'Bearer $token'}),
            );
          }
        } on DioException catch (e) {
          final code = e.response?.statusCode ?? 0;
          // 401/403 can succeed after sign-in or re-consent. 408/429 retry.
          // Other 4xx stay permanent so a refused write cannot block a later SOS.
          if (code == 401 || code == 403 || code == 408 || code == 429) {
            rethrow;
          }
          if (code >= 400 && code < 500) {
            throw const PermanentWriteRejection();
          }
          rethrow;
        }
      });
    } catch (_) {
      // Stay pending until a later reconnect succeeds.
    }
  }

  /// Guarantee at least one real profile exists.
  ///
  /// Saving a medicine needs a profile id the backend can store it under. On a
  /// fresh install there was none, and the app fell back to the literal string
  /// 'default' — so the medicines existed but belonged to a profile that never
  /// appeared in any list, and the household check could not scope them.
  Future<void> _ensureDefaultProfile() async {
    if (_profiles.isNotEmpty) {
      final known = _profiles.any((p) => p['profile_id'] == _activeProfileId);
      if (!known) {
        final first = _profiles.first;
        await _setActiveProfileQuietly(
          first['profile_id'] as String,
          (first['name'] as String?) ?? 'Me',
        );
      }
      return;
    }
    try {
      final token = await _getAuthToken();
      final response = await _dio.post(
        '${ApiConfig.baseUrl}/api/v1/profiles',
        data: {'name': 'Me'},
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      final profile = {
        'profile_id': response.data['profile_id'],
        'name': response.data['name'],
      };
      if (mounted) setState(() => _profiles.add(profile));
      await _setActiveProfileQuietly(
        profile['profile_id'] as String,
        profile['name'] as String,
      );
    } catch (_) {
      // Offline first launch: the app still works read-only, and the user can
      // add a profile from the drawer once they are online.
    }
  }

  Future<void> _setActiveProfileQuietly(String id, String name) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString('active_profile_id', id);
    await prefs.setString('active_profile_name', name);
    if (mounted) {
      setState(() {
        _activeProfileId = id;
        _activeProfileName = name;
      });
    }
  }

  // ── Auth ──────────────────────────────────────────────────────────────────

  Future<String?> _getAuthToken() async {
    try {
      final user = FirebaseAuth.instance.currentUser;
      if (user != null) return await user.getIdToken();
    } catch (_) {}
    return 'dev-token';
  }

  Future<void> _resolveHouseholdRole() async {
    try {
      final token = await _getAuthToken();
      final response = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/households',
        options: Options(
          headers: {'Authorization': 'Bearer $token'},
          receiveTimeout: const Duration(seconds: 10),
        ),
      );
      final households = (response.data['households'] as List<dynamic>? ?? [])
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();
      final approvedCaregiver = households.any((row) =>
          row['role']?.toString() == 'caregiver' &&
          row['status']?.toString() == 'approved');
      final approvedPatient = households.any((row) =>
          row['role']?.toString() == 'patient' &&
          row['status']?.toString() == 'approved');
      if (mounted) {
        setState(() {
          // Caregiver-only accounts open the linked-patient view. Dual
          // membership stays on the signed-in patient's own records, with a
          // separate path to linked patients. Never treat the caregiver's own
          // household as a linked patient.
          _isCaregiver = approvedCaregiver && !approvedPatient;
          _hasLinkedPatients = approvedCaregiver && approvedPatient;
          _checkingRole = false;
        });
      }
    } catch (_) {
      // Fail closed for caregiver reads: stay on the signed-in patient's own
      // records rather than guessing a linked household.
      if (mounted) {
        setState(() {
          _isCaregiver = false;
          _hasLinkedPatients = false;
          _checkingRole = false;
        });
      }
    }
  }

  // ── Profile persistence ────────────────────────────────────────────────────

  Future<void> _loadActiveProfile() async {
    final prefs = await SharedPreferences.getInstance();
    setState(() {
      _activeProfileId = prefs.getString('active_profile_id') ?? 'default';
      _activeProfileName = prefs.getString('active_profile_name') ?? 'Default';
    });
  }

  /// The profile id as the backend understands it.
  ///
  /// The app stores 'default' when no profile has been chosen; the API expects
  /// 'all' for "every patient, checked separately". Sending 'default' used to
  /// produce a 404 on every profile-scoped endpoint.
  String get _profileScope =>
      (_activeProfileId.isEmpty || _activeProfileId == 'default')
          ? 'all'
          : _activeProfileId;

  String get _scheduleProfileId {
    if (_activeProfileId.isNotEmpty &&
        _activeProfileId != 'default' &&
        _activeProfileId != 'all') {
      return _activeProfileId;
    }
    if (_profiles.isNotEmpty) {
      return _profiles.first['profile_id']?.toString() ?? _profileScope;
    }
    return _profileScope;
  }

  Future<void> _setActiveProfile(String id, String name) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString('active_profile_id', id);
    await prefs.setString('active_profile_name', name);
    setState(() {
      _activeProfileId = id;
      _activeProfileName = name;
    });
  }

  // ── Profiles API ──────────────────────────────────────────────────────────

  Future<void> _loadProfiles() async {
    try {
      final token = await _getAuthToken();
      final response = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/profiles',
        options: Options(
          headers: {'Authorization': 'Bearer $token'},
          receiveTimeout: const Duration(seconds: 10),
        ),
      );
      final data = response.data as Map<String, dynamic>;
      final list = (data['profiles'] as List<dynamic>? ?? [])
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();
      if (mounted) setState(() => _profiles = list);
    } catch (_) {
      // Non-critical — profiles drawer will just show empty on first launch
    }
  }

  Future<void> _createProfile() async {
    final nameCtrl = TextEditingController();
    final submitted = await showDialog<bool>(
      context: context,
      builder: (_) => AlertDialog(
        title: const Text('Add Household Member'),
        content: TextField(
          key: const Key('new_profile_name_field'),
          controller: nameCtrl,
          autofocus: true,
          decoration: const InputDecoration(
            hintText: 'e.g. Mum, Dad, Child',
            border: OutlineInputBorder(),
          ),
          textCapitalization: TextCapitalization.words,
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: const Text('Cancel'),
          ),
          ElevatedButton(
            key: const Key('add_profile_button'),
            onPressed: () => Navigator.pop(context, true),
            child: const Text('Add'),
          ),
        ],
      ),
    );

    if (submitted != true || nameCtrl.text.trim().isEmpty || !mounted) return;
    final name = nameCtrl.text.trim();

    try {
      final token = await _getAuthToken();
      final response = await _dio.post(
        '${ApiConfig.baseUrl}/api/v1/profiles',
        data: {'name': name},
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      final newProfile = {
        'profile_id': response.data['profile_id'],
        'name': response.data['name'],
      };
      setState(() => _profiles.add(newProfile));
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to create profile: $e')),
        );
      }
    }
  }

  Future<void> _deleteProfile(String profileId, String profileName) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (_) => AlertDialog(
        title: const Text('Delete Profile'),
        content: Text(
            'Delete "$profileName" and all their medications? This cannot be undone.'),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: const Text('Cancel'),
          ),
          TextButton(
            key: Key('confirm_delete_profile_$profileId'),
            onPressed: () => Navigator.pop(context, true),
            style: TextButton.styleFrom(foregroundColor: Colors.red),
            child: const Text('Delete'),
          ),
        ],
      ),
    );
    if (confirmed != true || !mounted) return;

    try {
      final token = await _getAuthToken();
      await _dio.delete(
        '${ApiConfig.baseUrl}/api/v1/profiles/$profileId',
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      setState(() => _profiles.removeWhere((p) => p['profile_id'] == profileId));

      // If the deleted profile was active, move to another real profile rather
      // than leaving the app pointed at a profile that no longer exists.
      if (_activeProfileId == profileId) {
        final remaining = _profiles
            .where((p) => p['profile_id'] != profileId)
            .toList();
        if (remaining.isNotEmpty) {
          await _setActiveProfileQuietly(
            remaining.first['profile_id'] as String,
            (remaining.first['name'] as String?) ?? 'Me',
          );
          await _ensureDefaultProfile();
        } else {
          await _ensureDefaultProfile();
        }
      }
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to delete profile: $e')),
        );
      }
    }
  }

  Future<void> _openProfileSheet() async {
    await showModalBottomSheet<void>(
      context: context,
      backgroundColor: Colors.white,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
      ),
      builder: (ctx) {
        return SafeArea(
          child: ListView(
            shrinkWrap: true,
            children: [
              const Padding(
                padding: EdgeInsets.fromLTRB(24, 20, 24, 8),
                child: Text(
                  'Household Profiles',
                  style: TextStyle(
                    fontSize: 18,
                    fontWeight: FontWeight.w800,
                    color: OrchestraTheme.forest,
                  ),
                ),
              ),
              ..._profiles.map((p) {
                final pid = p['profile_id']?.toString() ?? '';
                final pname = p['name']?.toString() ?? pid;
                final active = pid == _activeProfileId;
                return ListTile(
                  key: Key('profile_tile_$pid'),
                  title: Text(
                    pname,
                    style: TextStyle(
                      fontWeight: active ? FontWeight.w800 : FontWeight.w500,
                      fontSize: 18,
                    ),
                  ),
                  trailing: Row(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      if (active)
                        const Icon(Icons.check_circle, color: OrchestraTheme.forestButton),
                      if (!active)
                        IconButton(
                          key: Key('delete_profile_btn_$pid'),
                          icon: const Icon(Icons.delete_outline, color: Colors.red),
                          onPressed: () {
                            Navigator.pop(ctx);
                            _deleteProfile(pid, pname);
                          },
                        ),
                    ],
                  ),
                  onTap: () {
                    Navigator.pop(ctx);
                    _setActiveProfile(pid, pname);
                  },
                );
              }),
              ListTile(
                key: const Key('add_new_profile_tile'),
                leading: const Icon(Icons.add, color: OrchestraTheme.forestButton),
                title: const Text('Add Household Member'),
                onTap: () async {
                  Navigator.pop(ctx);
                  await _createProfile();
                },
              ),
              if (_hasLinkedPatients)
                ListTile(
                  key: const Key('linked_patients_tile'),
                  leading: const Icon(Icons.people_outline,
                      color: OrchestraTheme.forestButton),
                  title: const Text('Linked patients'),
                  onTap: () {
                    Navigator.pop(ctx);
                    Navigator.push(
                      context,
                      MaterialPageRoute(
                        builder: (_) => const CaregiverHomeScreen(),
                      ),
                    );
                  },
                ),
              ListTile(
                key: const Key('sos_inbox_tile'),
                leading: const Icon(Icons.inbox_outlined, color: OrchestraTheme.forestButton),
                title: const Text('SOS inbox'),
                onTap: () {
                  Navigator.pop(ctx);
                  Navigator.push(
                    context,
                    MaterialPageRoute(builder: (_) => const InboxScreen()),
                  );
                },
              ),
              ListTile(
                key: const Key('settings_tile'),
                leading: const Icon(Icons.settings_outlined, color: OrchestraTheme.forestButton),
                title: const Text('Settings'),
                onTap: () {
                  Navigator.pop(ctx);
                  Navigator.push(
                    context,
                    MaterialPageRoute(builder: (_) => const SettingsScreen()),
                  );
                },
              ),
              ListTile(
                key: const Key('about_tile'),
                leading: const Icon(Icons.info_outline, color: OrchestraTheme.forestButton),
                title: const Text('About App'),
                onTap: () {
                  Navigator.pop(ctx);
                  Navigator.push(
                    context,
                    MaterialPageRoute(builder: (_) => const AboutScreen()),
                  );
                },
              ),
              ListTile(
                key: const Key('sign_out_tile'),
                leading: const Icon(Icons.logout, color: Colors.red),
                title: const Text('Sign Out', style: TextStyle(color: Colors.red)),
                onTap: () async {
                  Navigator.pop(ctx);
                  final prefs = await SharedPreferences.getInstance();
                  await prefs.clear();
                  await FirebaseAuth.instance.signOut();
                },
              ),
            ],
          ),
        );
      },
    );
  }

  void _openFamily() {
    Navigator.push(
      context,
      MaterialPageRoute(builder: (_) => const FamilyScreen()),
    );
  }

  // ── Home UI ───────────────────────────────────────────────────────────────

  @override
  Widget build(BuildContext context) {
    if (_checkingRole) {
      return const Scaffold(
        backgroundColor: OrchestraTheme.canvas,
        body: Center(
          child: CircularProgressIndicator(color: OrchestraTheme.forestButton),
        ),
      );
    }
    if (_isCaregiver) {
      return const CaregiverHomeScreen();
    }

    return DoseHomeView(
      profileName: _activeProfileName,
      onSelectProfile: _openProfileSheet,
      onOpenFamily: _openFamily,
      scheduleBody: ScheduleScreen(
        key: ValueKey(_scheduleProfileId),
        profileId: _scheduleProfileId,
        embedded: true,
      ),
      onScan: () => Navigator.push(
        context,
        MaterialPageRoute(
          builder: (_) => CameraScreen(
            profileId: _activeProfileId,
            imageType: 'auto',
          ),
        ),
      ),
      onLedger: () => Navigator.push(
        context,
        MaterialPageRoute(
          builder: (_) => MedicationsScreen(
            profileId: _activeProfileId,
            profileName: _activeProfileName,
          ),
        ),
      ),
      onInteractions: () => Navigator.push(
        context,
        MaterialPageRoute(
          builder: (_) => InteractionsScreen(profileId: _profileScope),
        ),
      ),
      onFamilyTool: _openFamily,
      onSos: _showSosDialog,
    );
  }

  /// Show the SOS confirmation and send the emergency alert.
  ///
  /// Two things changed here, both of which used to make SOS do nothing at all:
  ///   1. the alert is identified by `alert_id`, the field the API actually
  ///      accepts (the old payload sent `interaction_id`, which the backend's
  ///      model does not carry, so every SOS was a 422/404);
  ///   2. the id comes from the check response the *server* just produced and
  ///      persisted, so the backend can validate it before notifying anyone.
  /// The delivery outcome is reported to the user verbatim: "sent to everyone"
  /// is only shown when everyone was actually reached.
  Future<void> _showSosDialog() async {
    var sosAttempted = false;
    var clientEventId = '';
    var alertId = '';
    try {
      final token = await _getAuthToken();
      final resp = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/interactions',
        queryParameters: {'profile_id': _profileScope},
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      final interactions = (resp.data['interactions'] as List<dynamic>?) ?? [];
      final top = interactions.isEmpty
          ? <String, dynamic>{}
          : Map<String, dynamic>.from(interactions.first as Map);
      final title = (top['title'] as String?) ?? 'an emergency';

      if (!mounted) return;
      final confirmed = await showDialog<bool>(
        context: context,
        builder: (ctx) => AlertDialog(
          title: const Text('\u{1F6A8} Send SOS alert?'),
          content: Text(
            'This records an SOS for your linked caregivers about:\n\n'
            '$title\n\n'
            'The inbox row is the record. A missing push does not mean the SOS failed to record.',
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(ctx, false),
              child: const Text('Cancel'),
            ),
            ElevatedButton(
              key: const Key('sos_confirm_button'),
              onPressed: () => Navigator.pop(ctx, true),
              style: ElevatedButton.styleFrom(
                backgroundColor: Colors.red,
                foregroundColor: Colors.white,
              ),
              child: const Text('Send alert'),
            ),
          ],
        ),
      );
      if (confirmed != true || !mounted) return;

      clientEventId = 'sos-${DateTime.now().microsecondsSinceEpoch}';
      alertId = top['id']?.toString() ?? '';
      sosAttempted = true;
      final sos = await _dio.post(
        '${ApiConfig.baseUrl}/api/v1/sos/alert',
        data: {
          'alert_id': alertId,
          'patient_name': _activeProfileName,
          'client_event_id': clientEventId,
        },
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );

      if (!mounted) return;
      final message = sos.data['message']?.toString() ??
          'SOS recorded. Open the inbox to confirm a caregiver has seen it.';
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(message),
          backgroundColor: Colors.red,
          duration: const Duration(seconds: 6),
        ),
      );
    } on DioException catch (e) {
      if (sosAttempted && e.response == null) {
        await LocalCacheService.queueSos(
          clientEventId: clientEventId,
          patientName: _activeProfileName,
          alertId: alertId,
        );
        if (!mounted) return;
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
            content: Text(
              'SOS is pending, not sent. It will be recorded when the phone reconnects.',
            ),
            backgroundColor: Colors.red,
            duration: Duration(seconds: 8),
          ),
        );
        return;
      }
      if (!mounted) return;
      final detail = e.response?.data?['detail']?.toString();
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(
            detail?.isNotEmpty == true
                ? detail!
                : 'Could not send the alert. Check your connection and try again.',
          ),
          backgroundColor: Colors.red.shade900,
          duration: const Duration(seconds: 8),
        ),
      );
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('SOS failed: $e')),
      );
    }
  }
}
