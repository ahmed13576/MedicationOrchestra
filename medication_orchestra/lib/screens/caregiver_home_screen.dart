import 'package:flutter/material.dart';
import 'package:dio/dio.dart';
import 'package:firebase_auth/firebase_auth.dart';
import 'package:shared_preferences/shared_preferences.dart';
import '../config/api_config.dart';
import '../theme/orchestra_theme.dart';
import '../widgets/dose_home_view.dart';
import 'family_screen.dart';
import 'inbox_screen.dart';
import 'schedule_screen.dart';

/// Caregiver view of a linked patient's household records.
///
/// Reads fail closed. List edits and dose logs stay closed until write tiers
/// are decided. SOS for the patient is not triggered from this view.
class CaregiverHomeScreen extends StatefulWidget {
  const CaregiverHomeScreen({super.key});

  @override
  State<CaregiverHomeScreen> createState() => _CaregiverHomeScreenState();
}

class _CaregiverHomeScreenState extends State<CaregiverHomeScreen> {
  final Dio _dio = Dio();
  bool _isLoading = true;
  String? _error;
  String _householdId = '';
  List<Map<String, dynamic>> _patients = [];
  String _patientId = '';
  String _patientName = 'Patient';
  List<Map<String, dynamic>> _medications = [];
  List<Map<String, dynamic>> _warnings = [];
  Map<String, dynamic>? _adherence;

  @override
  void initState() {
    super.initState();
    _loadPatients();
  }

  Future<String?> _getAuthToken() async {
    try {
      final user = FirebaseAuth.instance.currentUser;
      if (user != null) return await user.getIdToken();
    } catch (_) {}
    return 'dev-token';
  }

  Future<void> _loadPatients() async {
    setState(() {
      _isLoading = true;
      _error = null;
    });
    try {
      final token = await _getAuthToken();
      final household = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/households/current',
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      final householdId = household.data['household_id']?.toString() ?? '';
      if (householdId.isEmpty) {
        throw DioException(
          requestOptions: RequestOptions(path: '/households/current'),
          response: Response(
            requestOptions: RequestOptions(path: '/households/current'),
            statusCode: 403,
            data: {'detail': 'No approved household is linked.'},
          ),
        );
      }
      final patientsResp = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/households/$householdId/patients',
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      final patients = (patientsResp.data['patients'] as List<dynamic>? ?? [])
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();
      if (!mounted) return;
      setState(() {
        _householdId = householdId;
        _patients = patients;
        if (patients.isNotEmpty) {
          _patientId = patients.first['patient_id']?.toString() ?? '';
          _patientName = (patients.first['display_name']?.toString().isNotEmpty == true)
              ? patients.first['display_name'].toString()
              : 'Patient';
        }
        _isLoading = false;
      });
      if (_patientId.isNotEmpty) {
        await _loadPatientRecords();
      }
    } on DioException catch (e) {
      if (!mounted) return;
      setState(() {
        _patients = [];
        _medications = [];
        _warnings = [];
        _adherence = null;
        _error = e.response?.statusCode == 403
            ? 'Linked patient records stay hidden until consent and membership are approved.'
            : (e.response?.data?['detail']?.toString() ??
                'Could not load linked patients.');
        _isLoading = false;
      });
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _error = 'Could not load linked patients.';
        _isLoading = false;
      });
    }
  }

  Future<void> _loadPatientRecords() async {
    if (_householdId.isEmpty || _patientId.isEmpty) return;
    try {
      final token = await _getAuthToken();
      final headers = Options(headers: {'Authorization': 'Bearer $token'});
      final meds = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/households/$_householdId/patients/$_patientId/medications',
        options: headers,
      );
      final warnings = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/households/$_householdId/patients/$_patientId/warnings',
        options: headers,
      );
      final adherence = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/households/$_householdId/patients/$_patientId/adherence',
        options: headers,
      );
      final grouped = meds.data['medications'] as Map<String, dynamic>? ?? {};
      final flat = <Map<String, dynamic>>[];
      for (final value in grouped.values) {
        for (final item in (value as List<dynamic>? ?? [])) {
          flat.add(Map<String, dynamic>.from(item as Map));
        }
      }
      if (!mounted) return;
      setState(() {
        _medications = flat;
        _warnings = (warnings.data['interactions'] as List<dynamic>? ?? [])
            .map((e) => Map<String, dynamic>.from(e as Map))
            .toList();
        final profiles = (adherence.data['profiles'] as List<dynamic>? ?? [])
            .map((e) => Map<String, dynamic>.from(e as Map))
            .toList();
        var taken = 0;
        var skipped = 0;
        for (final profile in profiles) {
          taken += (profile['taken'] as num?)?.toInt() ?? 0;
          skipped += (profile['skipped'] as num?)?.toInt() ?? 0;
        }
        _adherence = {'taken': taken, 'skipped': skipped, 'profiles': profiles};
        _error = null;
      });
    } on DioException catch (e) {
      if (!mounted) return;
      setState(() {
        _medications = [];
        _warnings = [];
        _adherence = null;
        _error = e.response?.statusCode == 403
            ? 'Linked patient records stay hidden until consent and membership are approved.'
            : (e.response?.data?['detail']?.toString() ??
                'Could not read that patient record.');
      });
    }
  }

  Future<void> _pickPatient() async {
    await showModalBottomSheet<void>(
      context: context,
      builder: (ctx) => SafeArea(
        child: ListView(
          shrinkWrap: true,
          children: [
            const ListTile(title: Text('Linked patients')),
            ..._patients.map((patient) {
              final id = patient['patient_id']?.toString() ?? '';
              final name = (patient['display_name']?.toString().isNotEmpty == true)
                  ? patient['display_name'].toString()
                  : 'Patient';
              return ListTile(
                key: Key('caregiver_patient_$id'),
                title: Text(name),
                onTap: () {
                  Navigator.pop(ctx);
                  setState(() {
                    _patientId = id;
                    _patientName = name;
                  });
                  _loadPatientRecords();
                },
              );
            }),
            ListTile(
              key: const Key('caregiver_sign_out_tile'),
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
      ),
    );
  }

  void _openInbox() {
    Navigator.push(
      context,
      MaterialPageRoute(builder: (_) => const InboxScreen()),
    );
  }

  void _showLedger() {
    showModalBottomSheet<void>(
      context: context,
      builder: (_) => SafeArea(
        child: ListView(
          padding: const EdgeInsets.all(16),
          children: [
            const Text(
              'Medicines ledger',
              style: TextStyle(fontSize: 20, fontWeight: FontWeight.w800),
            ),
            const SizedBox(height: 8),
            const Text(
              'Read only. A caregiver cannot edit this list unless the patient granted edit.',
            ),
            const SizedBox(height: 12),
            if (_medications.isEmpty)
              const Text('No medicines on file for this patient.')
            else
              ..._medications.map((med) => ListTile(
                    title: Text(med['brand_name']?.toString() ?? 'Medicine'),
                    subtitle: Text(med['dosage']?.toString() ?? ''),
                  )),
          ],
        ),
      ),
    );
  }

  void _showWarnings() {
    showModalBottomSheet<void>(
      context: context,
      builder: (_) => SafeArea(
        child: ListView(
          padding: const EdgeInsets.all(16),
          children: [
            const Text(
              'Interaction warnings',
              style: TextStyle(fontSize: 20, fontWeight: FontWeight.w800),
            ),
            const SizedBox(height: 12),
            if (_warnings.isEmpty)
              const Text('No stored warnings for this patient.')
            else
              ..._warnings.map((alert) => ListTile(
                    title: Text(alert['title']?.toString() ?? 'Warning'),
                    subtitle: Text(alert['severity']?.toString() ?? ''),
                  )),
            if (_adherence != null) ...[
              const Divider(),
              Text(
                'Adherence: ${_adherence!['taken'] ?? 0} taken, '
                '${_adherence!['skipped'] ?? 0} skipped',
              ),
            ],
          ],
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    if (_isLoading) {
      return const Scaffold(
        backgroundColor: OrchestraTheme.canvas,
        body: Center(
          child: CircularProgressIndicator(color: OrchestraTheme.forestButton),
        ),
      );
    }
    if (_error != null && _patients.isEmpty) {
      return Scaffold(
        backgroundColor: OrchestraTheme.canvas,
        body: Center(
          child: Padding(
            padding: const EdgeInsets.all(24),
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                Text(_error!, textAlign: TextAlign.center),
                const SizedBox(height: 16),
                ElevatedButton(
                  key: const Key('caregiver_retry_button'),
                  onPressed: _loadPatients,
                  child: const Text('Try Again'),
                ),
              ],
            ),
          ),
        ),
      );
    }

    return DoseHomeView(
      profileName: _patientName,
      onSelectProfile: _pickPatient,
      onOpenFamily: () => Navigator.push(
        context,
        MaterialPageRoute(builder: (_) => const FamilyScreen()),
      ),
      scheduleBody: _error != null
          ? Padding(
              padding: const EdgeInsets.all(24),
              child: Text(_error!, textAlign: TextAlign.center),
            )
          : ScheduleScreen(
              key: ValueKey('caregiver-$_patientId'),
              profileId: 'caregiver-$_patientId',
              embedded: true,
              caregiverHouseholdId: _householdId,
              caregiverPatientId: _patientId,
            ),
      showScan: false,
      onScan: () {},
      onLedger: _showLedger,
      onInteractions: _showWarnings,
      onFamilyTool: () => Navigator.push(
        context,
        MaterialPageRoute(builder: (_) => const FamilyScreen()),
      ),
      onSos: _openInbox,
      sosLabel: 'SOS INBOX',
    );
  }
}
