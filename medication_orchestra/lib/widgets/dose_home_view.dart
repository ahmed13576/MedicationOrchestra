import 'package:flutter/material.dart';
import '../theme/orchestra_theme.dart';

/// Presentational shell for the approved dose-schedule home.
///
/// Data loading stays in [HomeScreen] / [CaregiverHomeScreen]. This widget is
/// the layout the Superdesign draft actually shows: Caring for + profile,
/// family button, today's doses, tools, disclaimer, and a persistent SOS bar.
class DoseHomeView extends StatelessWidget {
  final String profileName;
  final VoidCallback onSelectProfile;
  final VoidCallback onOpenFamily;
  final Widget scheduleBody;
  final VoidCallback onScan;
  final VoidCallback onLedger;
  final VoidCallback onInteractions;
  final VoidCallback onFamilyTool;
  final VoidCallback? onSos;
  final bool showScan;
  final String sosLabel;

  const DoseHomeView({
    super.key,
    required this.profileName,
    required this.onSelectProfile,
    required this.onOpenFamily,
    required this.scheduleBody,
    required this.onScan,
    required this.onLedger,
    required this.onInteractions,
    required this.onFamilyTool,
    this.onSos,
    this.showScan = true,
    this.sosLabel = 'EMERGENCY SOS',
  });

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: OrchestraTheme.canvas,
      body: Stack(
        children: [
          Column(
            children: [
              _Header(
                profileName: profileName,
                onSelectProfile: onSelectProfile,
                onOpenFamily: onOpenFamily,
              ),
              Expanded(
                child: ListView(
                  padding: EdgeInsets.fromLTRB(
                    0,
                    0,
                    0,
                    160 + MediaQuery.paddingOf(context).bottom,
                  ),
                  children: [
                    scheduleBody,
                    Padding(
                      padding: const EdgeInsets.fromLTRB(24, 8, 24, 0),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          const Text(
                            'Tools & Records',
                            style: TextStyle(
                              fontSize: 20,
                              fontWeight: FontWeight.w700,
                              color: OrchestraTheme.forest,
                            ),
                          ),
                          const SizedBox(height: 16),
                          GridView(
                            shrinkWrap: true,
                            physics: const NeverScrollableScrollPhysics(),
                            gridDelegate:
                                const SliverGridDelegateWithFixedCrossAxisCount(
                              crossAxisCount: 2,
                              mainAxisSpacing: 16,
                              crossAxisSpacing: 16,
                              mainAxisExtent: 148,
                            ),
                            children: [
                              if (showScan)
                                _ToolTile(
                                  key: const Key('scan_prescription_button'),
                                  icon: Icons.document_scanner_outlined,
                                  label: 'Scan Meds',
                                  onTap: onScan,
                                ),
                              _ToolTile(
                                key: const Key('my_medications_button'),
                                icon: Icons.medication_outlined,
                                label: 'Ledger',
                                onTap: onLedger,
                              ),
                              _ToolTile(
                                key: const Key('check_interactions_button'),
                                icon: Icons.warning_amber_rounded,
                                label: 'Interactions',
                                iconColor: OrchestraTheme.warning,
                                iconBg: const Color(0xFFFFF7ED),
                                onTap: onInteractions,
                              ),
                              _ToolTile(
                                key: const Key('family_tool_button'),
                                icon: Icons.person_add_alt_1_outlined,
                                label: 'Family',
                                onTap: onFamilyTool,
                              ),
                            ],
                          ),
                          const SizedBox(height: 28),
                          const Text(
                            'DISCLAIMER: This application provides general drug interaction '
                            'information for educational purposes only. It is not a substitute '
                            'for professional medical advice. Always consult your doctor or '
                            'pharmacist before changing medication schedules.',
                            textAlign: TextAlign.center,
                            style: TextStyle(
                              fontSize: 13,
                              height: 1.45,
                              color: Color(0xFF94A3B8),
                            ),
                          ),
                        ],
                      ),
                    ),
                  ],
                ),
              ),
            ],
          ),
          if (onSos != null)
            Positioned(
              left: 0,
              right: 0,
              bottom: 0,
              child: IgnorePointer(
                ignoring: false,
                child: Container(
                  padding: EdgeInsets.fromLTRB(
                    24,
                    24,
                    24,
                    28 + MediaQuery.paddingOf(context).bottom,
                  ),
                  decoration: const BoxDecoration(
                    gradient: LinearGradient(
                      begin: Alignment.topCenter,
                      end: Alignment.bottomCenter,
                      colors: [
                        Color(0x00F8FAFC),
                        OrchestraTheme.canvas,
                        OrchestraTheme.canvas,
                      ],
                    ),
                  ),
                  child: SizedBox(
                    height: 80,
                    width: double.infinity,
                    child: ElevatedButton(
                      key: const Key('sos_fab'),
                      onPressed: onSos,
                      style: ElevatedButton.styleFrom(
                        backgroundColor: OrchestraTheme.sos,
                        foregroundColor: Colors.white,
                        elevation: 8,
                        shadowColor: OrchestraTheme.sos.withValues(alpha: 0.35),
                        shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(24),
                        ),
                      ),
                      child: FittedBox(
                        fit: BoxFit.scaleDown,
                        child: Row(
                          mainAxisAlignment: MainAxisAlignment.center,
                          children: [
                            const Icon(Icons.sos, size: 36),
                            const SizedBox(width: 12),
                            Text(
                              sosLabel,
                              style: const TextStyle(
                                fontSize: 22,
                                fontWeight: FontWeight.w800,
                                letterSpacing: 0.4,
                              ),
                            ),
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
              ),
            ),
        ],
      ),
    );
  }
}

class _Header extends StatelessWidget {
  final String profileName;
  final VoidCallback onSelectProfile;
  final VoidCallback onOpenFamily;

  const _Header({
    required this.profileName,
    required this.onSelectProfile,
    required this.onOpenFamily,
  });

  @override
  Widget build(BuildContext context) {
    return Container(
      width: double.infinity,
      padding: EdgeInsets.fromLTRB(
        24,
        MediaQuery.of(context).padding.top + 16,
        24,
        16,
      ),
      decoration: const BoxDecoration(
        color: Colors.white,
        border: Border(bottom: BorderSide(color: OrchestraTheme.line)),
      ),
      child: Row(
        children: [
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text(
                  'Caring for',
                  style: TextStyle(
                    fontSize: 16,
                    fontWeight: FontWeight.w500,
                    color: OrchestraTheme.muted,
                  ),
                ),
                InkWell(
                  key: const Key('profile_selector_button'),
                  onTap: onSelectProfile,
                  child: Row(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Flexible(
                        child: Text(
                          profileName,
                          overflow: TextOverflow.ellipsis,
                          style: const TextStyle(
                            fontSize: 30,
                            fontWeight: FontWeight.w800,
                            color: OrchestraTheme.forest,
                            letterSpacing: -0.4,
                          ),
                        ),
                      ),
                      const SizedBox(width: 4),
                      const Icon(
                        Icons.keyboard_arrow_down,
                        size: 28,
                        color: OrchestraTheme.forest,
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),
          Material(
            color: OrchestraTheme.forestSoft,
            shape: const CircleBorder(),
            child: InkWell(
              key: const Key('family_nav_button'),
              customBorder: const CircleBorder(),
              onTap: onOpenFamily,
              child: const SizedBox(
                width: 56,
                height: 56,
                child: Icon(Icons.groups_outlined, size: 30, color: OrchestraTheme.forest),
              ),
            ),
          ),
        ],
      ),
    );
  }
}

class _ToolTile extends StatelessWidget {
  final IconData icon;
  final String label;
  final VoidCallback onTap;
  final Color iconColor;
  final Color iconBg;

  const _ToolTile({
    super.key,
    required this.icon,
    required this.label,
    required this.onTap,
    this.iconColor = OrchestraTheme.forestButton,
    this.iconBg = OrchestraTheme.forestSoft,
  });

  @override
  Widget build(BuildContext context) {
    return Material(
      color: Colors.white,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(24),
        side: const BorderSide(color: OrchestraTheme.line),
      ),
      child: InkWell(
        onTap: onTap,
        borderRadius: BorderRadius.circular(24),
        child: Padding(
          padding: const EdgeInsets.all(16),
          child: Column(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              Container(
                width: 56,
                height: 56,
                decoration: BoxDecoration(color: iconBg, shape: BoxShape.circle),
                child: Icon(icon, size: 28, color: iconColor),
              ),
              const SizedBox(height: 12),
              Text(
                label,
                textAlign: TextAlign.center,
                maxLines: 2,
                overflow: TextOverflow.ellipsis,
                style: const TextStyle(
                  fontSize: 16,
                  fontWeight: FontWeight.w700,
                  color: OrchestraTheme.ink,
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
