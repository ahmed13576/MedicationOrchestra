import 'package:flutter/material.dart';
import 'package:dio/dio.dart';
import 'package:firebase_auth/firebase_auth.dart';
import '../config/api_config.dart';
import 'inbox_screen.dart';

/// Household linking by invite. Device tokens are never pasted here.
class FamilyScreen extends StatefulWidget {
  const FamilyScreen({super.key});

  @override
  State<FamilyScreen> createState() => _FamilyScreenState();
}

class _FamilyScreenState extends State<FamilyScreen> {
  final Dio _dio = Dio();

  bool _isLoading = true;
  String? _error;
  List<Map<String, dynamic>> _caregivers = [];
  List<Map<String, dynamic>> _invites = [];

  @override
  void initState() {
    super.initState();
    _loadMembers();
  }

  Future<String?> _getAuthToken() async {
    try {
      final user = FirebaseAuth.instance.currentUser;
      if (user != null) return await user.getIdToken();
    } catch (_) {}
    return 'dev-token';
  }

  Future<void> _loadMembers() async {
    setState(() {
      _isLoading = true;
      _error = null;
    });
    try {
      final token = await _getAuthToken();
      final resp = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/households/current',
        options: Options(
          headers: {'Authorization': 'Bearer $token'},
          receiveTimeout: const Duration(seconds: 10),
        ),
      );
      final data = resp.data as Map<String, dynamic>;
      final caregivers = (data['caregivers'] as List<dynamic>? ?? [])
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();
      final invites = (data['invites'] as List<dynamic>? ?? [])
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();
      setState(() {
        _caregivers = caregivers;
        _invites = invites;
        _isLoading = false;
      });
    } catch (e) {
      setState(() {
        _error = 'Failed to load linked caregivers: $e';
        _isLoading = false;
      });
    }
  }

  Future<void> _revokeMember(String memberUid) async {
    try {
      final token = await _getAuthToken();
      final current = await _dio.get(
        '${ApiConfig.baseUrl}/api/v1/households/current',
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      final householdId = current.data['household_id']?.toString() ?? '';
      if (householdId.isEmpty) return;
      await _dio.post(
        '${ApiConfig.baseUrl}/api/v1/households/$householdId/members/$memberUid/revoke',
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      await _loadMembers();
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('Failed to revoke caregiver: $e')),
      );
    }
  }

  Future<void> _showAddMemberSheet() async {
    final inviteCtrl = TextEditingController();
    final formKey = GlobalKey<FormState>();

    await showModalBottomSheet(
      context: context,
      isScrollControlled: true,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(16)),
      ),
      builder: (ctx) => Padding(
        padding: EdgeInsets.only(
          left: 24,
          right: 24,
          top: 24,
          bottom: MediaQuery.of(ctx).viewInsets.bottom + 24,
        ),
        child: Form(
          key: formKey,
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              const Text(
                'Link a caregiver',
                style: TextStyle(
                    fontSize: 18, fontWeight: FontWeight.bold),
              ),
              const SizedBox(height: 6),
              const Text(
                'Create an invite for a caregiver, or accept an invite you were given. '
                'Access starts only after the person whose records would be shared approves.',
                style: TextStyle(fontSize: 12, color: Colors.grey),
              ),
              const SizedBox(height: 16),
              ElevatedButton(
                key: const Key('create_invite_button'),
                onPressed: () async {
                  Navigator.pop(ctx);
                  await _createInvite();
                },
                style: ElevatedButton.styleFrom(
                  backgroundColor: const Color(0xFF1A73E8),
                  foregroundColor: Colors.white,
                  padding: const EdgeInsets.symmetric(vertical: 14),
                ),
                child: const Text('Create caregiver invite'),
              ),
              const SizedBox(height: 16),
              TextFormField(
                key: const Key('invite_id_field'),
                controller: inviteCtrl,
                decoration: const InputDecoration(
                  labelText: 'Invite id',
                  hintText: 'Paste the invite id you were given',
                  border: OutlineInputBorder(),
                ),
                validator: (v) =>
                    (v == null || v.trim().isEmpty) ? 'Invite id is required' : null,
              ),
              const SizedBox(height: 12),
              ElevatedButton(
                key: const Key('accept_invite_button'),
                onPressed: () async {
                  if (!formKey.currentState!.validate()) return;
                  Navigator.pop(ctx);
                  await _acceptInvite(inviteCtrl.text.trim());
                },
                child: const Text('Accept invite'),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Future<void> _createInvite() async {
    try {
      final token = await _getAuthToken();
      final resp = await _dio.post(
        '${ApiConfig.baseUrl}/api/v1/invites',
        data: {'role': 'caregiver'},
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      final inviteId = resp.data['invite_id']?.toString() ?? '';
      if (!mounted) return;
      await showDialog<void>(
        context: context,
        builder: (ctx) => AlertDialog(
          title: const Text('Invite created'),
          content: SelectableText(
            'Share this invite id with the caregiver:\n\n$inviteId\n\n'
            'They must accept it. You still need to approve the link before they can read records.',
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(ctx),
              child: const Text('Close'),
            ),
            TextButton(
              onPressed: () async {
                Navigator.pop(ctx);
                await _approveInvite(inviteId);
              },
              child: const Text('Approve after they accept'),
            ),
          ],
        ),
      );
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('Failed to create invite: $e')),
      );
    }
  }

  Future<void> _acceptInvite(String inviteId) async {
    try {
      final token = await _getAuthToken();
      await _dio.post(
        '${ApiConfig.baseUrl}/api/v1/invites/$inviteId/accept',
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('Invite accepted. Access waits until the patient approves.'),
        ),
      );
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('Failed to accept invite: $e')),
      );
    }
  }

  Future<void> _approveInvite(String inviteId) async {
    try {
      final token = await _getAuthToken();
      await _dio.post(
        '${ApiConfig.baseUrl}/api/v1/invites/$inviteId/approve',
        options: Options(headers: {'Authorization': 'Bearer $token'}),
      );
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('Caregiver link approved.')),
      );
      await _loadMembers();
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('Failed to approve invite: $e')),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('Linked caregivers'),
        backgroundColor: Theme.of(context).colorScheme.inversePrimary,
      ),
      floatingActionButton: FloatingActionButton(
        key: const Key('add_family_member_fab'),
        onPressed: _showAddMemberSheet,
        backgroundColor: const Color(0xFF1A73E8),
        foregroundColor: Colors.white,
        child: const Icon(Icons.person_add),
      ),
      body: _buildBody(),
    );
  }

  Widget _buildBody() {
    if (_isLoading) {
      return const Center(child: CircularProgressIndicator());
    }

    if (_error != null) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              const Icon(Icons.error_outline, size: 48, color: Colors.red),
              const SizedBox(height: 12),
              Text(_error!, textAlign: TextAlign.center),
              const SizedBox(height: 20),
              ElevatedButton.icon(
                onPressed: _loadMembers,
                icon: const Icon(Icons.refresh),
                label: const Text('Retry'),
              ),
            ],
          ),
        ),
      );
    }

    final pending = _invites
        .where((row) =>
            row['status'] == 'pending' || row['status'] == 'accepted')
        .toList();

    if (_caregivers.isEmpty && pending.isEmpty) {
      return ListView(
        padding: const EdgeInsets.all(24),
        children: [
          ListTile(
            key: const Key('family_inbox_tile'),
            leading: const Icon(Icons.inbox_outlined),
            title: const Text('SOS inbox'),
            subtitle: const Text(
              'The inbox row is the record. A missing push is not delivery.',
            ),
            onTap: () => Navigator.push(
              context,
              MaterialPageRoute(builder: (_) => const InboxScreen()),
            ),
          ),
          const SizedBox(height: 32),
          const Icon(Icons.family_restroom, size: 64, color: Colors.grey),
          const SizedBox(height: 16),
          const Text(
            'No linked caregivers yet.',
            style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold),
            textAlign: TextAlign.center,
          ),
          const SizedBox(height: 8),
          const Text(
            'Tap + to create or accept an invite.\n'
            'A caregiver can read records only after you approve the link.',
            textAlign: TextAlign.center,
            style: TextStyle(color: Colors.grey, fontSize: 14),
          ),
        ],
      );
    }

    return ListView(
      padding: const EdgeInsets.symmetric(vertical: 8),
      children: [
        ListTile(
          key: const Key('family_inbox_tile'),
          leading: const Icon(Icons.inbox_outlined),
          title: const Text('SOS inbox'),
          subtitle: const Text('The inbox row is the record. A missing push is not delivery.'),
          onTap: () => Navigator.push(
            context,
            MaterialPageRoute(builder: (_) => const InboxScreen()),
          ),
        ),
        Padding(
          padding: const EdgeInsets.fromLTRB(16, 16, 16, 4),
          child: Text(
            '${_caregivers.length} approved caregiver(s) will receive SOS alerts',
            style: const TextStyle(fontSize: 13, color: Colors.grey),
          ),
        ),
        ..._caregivers.map((member) {
          final id = member['uid']?.toString() ?? '';
          return ListTile(
            key: Key('caregiver_tile_$id'),
            leading: const CircleAvatar(
              backgroundColor: Color(0xFFE8F0FE),
              child: Icon(Icons.person, color: Color(0xFF1A73E8)),
            ),
            title: Text(id, style: const TextStyle(fontWeight: FontWeight.w600)),
            subtitle: const Text('Approved caregiver',
                style: TextStyle(fontSize: 12, color: Colors.grey)),
            trailing: IconButton(
              key: Key('revoke_member_btn_$id'),
              icon: const Icon(Icons.link_off, color: Colors.red),
              tooltip: 'Revoke caregiver',
              onPressed: () => _revokeMember(id),
            ),
          );
        }),
        if (pending.isNotEmpty)
          const Padding(
            padding: EdgeInsets.fromLTRB(16, 16, 16, 4),
            child: Text(
              'Invites waiting for accept or approval',
              style: TextStyle(fontSize: 13, color: Colors.grey),
            ),
          ),
        ...pending.map((invite) {
          final inviteId = invite['invite_id']?.toString() ?? '';
          final status = invite['status']?.toString() ?? '';
          return ListTile(
            key: Key('invite_tile_$inviteId'),
            title: Text(inviteId, maxLines: 1, overflow: TextOverflow.ellipsis),
            subtitle: Text('Status: $status'),
            trailing: status == 'accepted'
                ? TextButton(
                    key: Key('approve_invite_$inviteId'),
                    onPressed: () => _approveInvite(inviteId),
                    child: const Text('Approve'),
                  )
                : null,
          );
        }),
      ],
    );
  }
}
