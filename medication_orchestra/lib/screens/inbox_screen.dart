import 'package:flutter/material.dart';
import 'package:dio/dio.dart';
import 'package:firebase_auth/firebase_auth.dart';
import '../config/api_config.dart';
import '../theme/orchestra_theme.dart';

/// Durable SOS inbox. The row is the record; a missing push is not delivery.
class InboxScreen extends StatefulWidget {
  const InboxScreen({super.key});

  @override
  State<InboxScreen> createState() => _InboxScreenState();
}

class _InboxScreenState extends State<InboxScreen> {
  final Dio _dio = Dio();
  bool _isLoading = true;
  String? _error;
  List<Map<String, dynamic>> _events = [];

  @override
  void initState() {
    super.initState();
    _loadInbox();
  }

  Future<String?> _getAuthToken() async {
    try {
      final user = FirebaseAuth.instance.currentUser;
      if (user != null) return await user.getIdToken();
    } catch (_) {}
    return 'dev-token';
  }

  Future<void> _loadInbox() async {
    setState(() {
      _isLoading = true;
      _error = null;
    });
    try {
      final token = await _getAuthToken();
      final response = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/sos/inbox',
        options: Options(
          headers: {'Authorization': 'Bearer $token'},
          receiveTimeout: const Duration(seconds: 15),
        ),
      );
      final events = (response.data['events'] as List<dynamic>? ?? [])
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();
      if (!mounted) return;
      setState(() {
        _events = events;
        _isLoading = false;
      });
    } on DioException catch (e) {
      if (!mounted) return;
      setState(() {
        _events = [];
        _error = e.response?.statusCode == 403
            ? 'SOS inbox is hidden until consent or membership is restored.'
            : (e.response?.data?['detail']?.toString() ??
                'Could not load the SOS inbox.');
        _isLoading = false;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _events = [];
        _error = 'Could not load the SOS inbox.';
        _isLoading = false;
      });
    }
  }

  Future<void> _openRow(String sosId) async {
    try {
      final token = await _getAuthToken();
      await _dio.post(
        '${ApiConfig.baseUrl}/api/v1/sos/$sosId/open',
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      await _loadInbox();
    } on DioException catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(
            e.response?.data?['detail']?.toString() ??
                'Could not open that SOS record.',
          ),
        ),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: OrchestraTheme.canvas,
      appBar: AppBar(
        title: const Text('SOS inbox'),
        actions: [
          IconButton(
            key: const Key('inbox_refresh_button'),
            onPressed: _isLoading ? null : _loadInbox,
            icon: const Icon(Icons.refresh),
          ),
        ],
      ),
      body: _buildBody(),
    );
  }

  Widget _buildBody() {
    if (_isLoading) {
      return const Center(
        child: CircularProgressIndicator(color: OrchestraTheme.forestButton),
      );
    }
    if (_error != null) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              Text(_error!, textAlign: TextAlign.center),
              const SizedBox(height: 16),
              ElevatedButton(
                key: const Key('inbox_retry_button'),
                onPressed: _loadInbox,
                child: const Text('Try Again'),
              ),
            ],
          ),
        ),
      );
    }
    if (_events.isEmpty) {
      return const Center(
        child: Padding(
          padding: EdgeInsets.all(24),
          child: Text(
            'No SOS records yet.\nThe inbox row is the record. A missing push does not mean an SOS failed to record.',
            textAlign: TextAlign.center,
            style: TextStyle(fontSize: 16, color: OrchestraTheme.muted),
          ),
        ),
      );
    }
    return ListView.separated(
      padding: const EdgeInsets.all(16),
      itemCount: _events.length,
      separatorBuilder: (_, __) => const SizedBox(height: 12),
      itemBuilder: (context, index) {
        final event = _events[index];
        final sosId = event['sos_id']?.toString() ?? '';
        final hasReceipt = event['has_receipt'] == true;
        final opened = event['opened_at'] != null;
        final caregiverOpened = event['caregiver_opened_at'] != null;
        final subtitle = hasReceipt
            ? (opened
                ? 'Opened ${event['opened_at']}'
                : 'Unopened. Open this row to record that it was seen.')
            : (caregiverOpened
                ? 'A caregiver opened this at ${event['caregiver_opened_at']}.'
                : 'Waiting for a caregiver to open this.');
        return Material(
          color: Colors.white,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(20),
            side: const BorderSide(color: OrchestraTheme.line),
          ),
          child: ListTile(
            key: Key('sos_inbox_row_$sosId'),
            title: Text(
              'SOS ${sosId.isEmpty ? '' : sosId}',
              style: const TextStyle(fontWeight: FontWeight.w700),
            ),
            subtitle: Text(subtitle),
            trailing: hasReceipt
                ? (opened
                    ? const Icon(Icons.mark_email_read_outlined)
                    : TextButton(
                        key: Key('sos_open_$sosId'),
                        onPressed: sosId.isEmpty ? null : () => _openRow(sosId),
                        child: const Text('Open'),
                      ))
                : Icon(
                    caregiverOpened
                        ? Icons.mark_email_read_outlined
                        : Icons.mark_email_unread_outlined,
                  ),
          ),
        );
      },
    );
  }
}
