import 'dart:async';

import 'package:flutter/material.dart';
import 'package:intl/intl.dart';
import '../l10n.dart';
import '../services/auth_store.dart';
import '../services/backend_api.dart';
import '../widgets/risk_flag.dart';
import 'reconciliation_screen.dart';
import 'offline_safety_screen.dart';
import 'privacy_settings_screen.dart';
import 'transaction_history_screen.dart';

class DashboardScreen extends StatefulWidget {
  const DashboardScreen({super.key});

  @override
  State<DashboardScreen> createState() => _DashboardScreenState();
}

String _reviewStatusLabel(String status) => switch (status) {
      'Open' => L.t('open'),
      'Investigating' => L.t('investigating'),
      'Confirmed Fraud' => L.t('confirmed_fraud'),
      'False Positive' => L.t('false_positive'),
      _ => status,
    };

class _DashboardScreenState extends State<DashboardScreen> {
  static const _statuses = [
    'Open',
    'Investigating',
    'Confirmed Fraud',
    'False Positive',
  ];

  late Future<List<Map<String, dynamic>>> _history;
  late Future<List<Map<String, dynamic>>> _users;
  late Future<List<Map<String, dynamic>>> _escalations;
  late Future<List<Map<String, dynamic>>> _feedback;
  late Future<List<Map<String, dynamic>>> _notifications;
  late Future<List<Map<String, dynamic>>> _privacyRequests;
  late Future<Map<String, dynamic>> _modelMonitoring;
  late Future<Map<String, dynamic>> _modelEvaluation;
  late Future<Map<String, dynamic>> _retentionPolicy;
  Timer? _notificationRefreshTimer;

  @override
  void initState() {
    super.initState();
    _history = _load();
    _users = _loadUsers();
    _escalations = _loadEscalations();
    _feedback = _loadFeedback();
    _notifications = _loadNotifications();
    _privacyRequests = _loadPrivacyRequests();
    _modelMonitoring = _loadModelMonitoring();
    _modelEvaluation = _loadModelEvaluation();
    _retentionPolicy = _loadRetentionPolicy();
    _notificationRefreshTimer = Timer.periodic(
      const Duration(minutes: 1),
      (_) {
        if (mounted) {
          setState(() => _notifications = _loadNotifications());
        }
      },
    );
  }

  Future<List<Map<String, dynamic>>> _load() => BackendApi.instance.history(
        admin: AuthStore.instance.isAdmin,
      );

  Future<List<Map<String, dynamic>>> _loadUsers() => AuthStore.instance.isAdmin
      ? BackendApi.instance.listUsers()
      : Future.value(const <Map<String, dynamic>>[]);

  Future<List<Map<String, dynamic>>> _loadEscalations() =>
      AuthStore.instance.isAdmin
          ? BackendApi.instance.incidentEscalations(admin: true)
          : Future.value(const <Map<String, dynamic>>[]);

  Future<List<Map<String, dynamic>>> _loadFeedback() => AuthStore
          .instance.isAdmin
      ? BackendApi.instance.transactionFeedback(admin: true, status: 'pending')
      : Future.value(const <Map<String, dynamic>>[]);

  Future<List<Map<String, dynamic>>> _loadNotifications() =>
      BackendApi.instance.notifications();

  Future<List<Map<String, dynamic>>> _loadPrivacyRequests() =>
      AuthStore.instance.isAdmin
          ? BackendApi.instance.adminDataRequests()
          : Future.value(const <Map<String, dynamic>>[]);

  Future<Map<String, dynamic>> _loadModelMonitoring() =>
      AuthStore.instance.isAdmin
          ? BackendApi.instance.fraudModelMonitoring()
          : Future.value(const <String, dynamic>{});

  Future<Map<String, dynamic>> _loadModelEvaluation() =>
      AuthStore.instance.isAdmin
          ? BackendApi.instance.fraudModelEvaluation()
          : Future.value(const <String, dynamic>{});

  Future<Map<String, dynamic>> _loadRetentionPolicy() =>
      AuthStore.instance.isAdmin
          ? BackendApi.instance.dataRetentionPolicy()
          : Future.value(const <String, dynamic>{});

  @override
  void dispose() {
    _notificationRefreshTimer?.cancel();
    super.dispose();
  }

  Future<void> _refresh() async {
    setState(() {
      _history = _load();
      _users = _loadUsers();
      _escalations = _loadEscalations();
      _feedback = _loadFeedback();
      _notifications = _loadNotifications();
      _privacyRequests = _loadPrivacyRequests();
      _modelMonitoring = _loadModelMonitoring();
      _modelEvaluation = _loadModelEvaluation();
      _retentionPolicy = _loadRetentionPolicy();
    });
    try {
      await Future.wait([
        _history,
        _users,
        _escalations,
        _feedback,
        _notifications,
        _privacyRequests,
        _modelMonitoring,
        _modelEvaluation,
        _retentionPolicy,
      ]);
    } catch (_) {
      // The FutureBuilders show their own errors and retry buttons.
    }
  }

  Future<void> _reviewPrivacyRequest(
      Map<String, dynamic> item, String status) async {
    if (status == 'completed') {
      final confirmed = await showDialog<bool>(
        context: context,
        builder: (dialogContext) => AlertDialog(
          title: Text(L.t('privacy_complete_deletion')),
          content: Text(L.t('privacy_confirm_completion')),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(dialogContext, false),
              child: Text(L.t('cancel')),
            ),
            FilledButton(
              onPressed: () => Navigator.pop(dialogContext, true),
              child: Text(L.t('privacy_complete_deletion')),
            ),
          ],
        ),
      );
      if (confirmed != true) return;
    }
    try {
      await BackendApi.instance.reviewDataRequest(
        id: (item['id'] as num).toInt(),
        status: status,
      );
      if (mounted) setState(() => _privacyRequests = _loadPrivacyRequests());
    } on ApiException catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(error.message)),
        );
      }
    }
  }

  Future<void> _markNotificationRead(int id) async {
    try {
      await BackendApi.instance.markNotificationRead(id);
      if (mounted) setState(() => _notifications = _loadNotifications());
    } on ApiException catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(error.message)),
        );
      }
    }
  }

  String _notificationMessage(String kind) => switch (kind) {
        'verification_verified' => L.t('notification_verified'),
        'verification_not_verified' => L.t('notification_not_verified'),
        'verification_unable_to_verify' => L.t('notification_unable_to_verify'),
        _ => L.t('notification_title'),
      };

  String _monitoringPercent(Object? value) => value is num
      ? '${(value * 100).toStringAsFixed(1)}%'
      : L.t('monitoring_unavailable');

  String _monitoringScore(Object? value) =>
      value is num ? value.toStringAsFixed(1) : L.t('monitoring_unavailable');

  Widget _buildModelMonitoring() {
    return Card(
      child: ExpansionTile(
        leading: const Icon(Icons.monitor_heart_outlined),
        title: Text(L.t('model_monitoring_title')),
        subtitle: Text(L.t('model_monitoring_subtitle')),
        children: [
          FutureBuilder<Map<String, dynamic>>(
            future: _modelMonitoring,
            builder: (context, snapshot) {
              if (snapshot.hasError) {
                return ListTile(
                  title: Text(L.t('admin_load_fail')),
                  trailing: IconButton(
                    tooltip: L.t('retry'),
                    onPressed: () => setState(
                        () => _modelMonitoring = _loadModelMonitoring()),
                    icon: const Icon(Icons.refresh),
                  ),
                );
              }
              if (!snapshot.hasData) {
                return const Padding(
                  padding: EdgeInsets.all(16),
                  child: LinearProgressIndicator(),
                );
              }

              final report = snapshot.data!;
              final current = report['current'] as Map<String, dynamic>;
              final previous = report['previous'] as Map<String, dynamic>;
              final performance =
                  report['reviewed_performance'] as Map<String, dynamic>;
              final driftEvaluated =
                  report['prediction_drift_evaluated'] == true;
              final performanceEvaluated =
                  report['performance_alert_evaluated'] == true;
              return Column(
                children: [
                  ListTile(
                    title: Text(L.t('monitoring_samples')),
                    subtitle: Text(
                      '${current['sample_count']} • ${L.t('monitoring_previous')}: '
                      '${previous['sample_count']}',
                    ),
                  ),
                  ListTile(
                    title: Text(L.t('monitoring_mean_score')),
                    subtitle: Text(
                      '${_monitoringScore(current['mean_model_score'])} • '
                      '${L.t('monitoring_change')}: '
                      '${_monitoringScore(report['mean_model_score_change'])}',
                    ),
                  ),
                  ListTile(
                    title: Text(L.t('monitoring_high_risk_rate')),
                    subtitle: Text(
                      '${_monitoringPercent(current['high_risk_rate'])} • '
                      '${L.t('monitoring_change')}: '
                      '${_monitoringPercent(report['high_risk_rate_change'])}',
                    ),
                  ),
                  ListTile(
                    title: Text(L.t('monitoring_prediction_drift')),
                    subtitle: Text(
                      !driftEvaluated
                          ? L.t('monitoring_insufficient_data')
                          : report['prediction_drift_detected'] == true
                              ? L.t('monitoring_drift_detected')
                              : L.t('monitoring_no_drift'),
                    ),
                  ),
                  ListTile(
                    title: Text(L.t('monitoring_reviewed_performance')),
                    subtitle: Text(
                      '${performance['sample_count']} • '
                      '${L.t('monitoring_accuracy')}: '
                      '${_monitoringPercent(performance['accuracy'])}\n'
                      '${L.t('monitoring_precision')}: '
                      '${_monitoringPercent(performance['precision'])} • '
                      '${L.t('monitoring_recall')}: '
                      '${_monitoringPercent(performance['recall'])} • '
                      'F1: ${_monitoringPercent(performance['f1_score'])}',
                    ),
                  ),
                  ListTile(
                    title: Text(L.t('monitoring_performance_alert')),
                    subtitle: Text(
                      !performanceEvaluated
                          ? L.t('monitoring_insufficient_data')
                          : report['possible_performance_degradation'] == true
                              ? L.t('monitoring_degradation')
                              : L.t('monitoring_no_degradation'),
                    ),
                  ),
                  Padding(
                    padding: const EdgeInsets.fromLTRB(16, 0, 16, 12),
                    child: Text(
                      L.t('monitoring_threshold_note'),
                      style: Theme.of(context).textTheme.bodySmall,
                    ),
                  ),
                ],
              );
            },
          ),
        ],
      ),
    );
  }

  Widget _buildModelEvaluation() {
    return Card(
      child: ExpansionTile(
        leading: const Icon(Icons.fact_check_outlined),
        title: Text(L.t('model_evaluation_title')),
        subtitle: Text(L.t('model_evaluation_subtitle')),
        children: [
          FutureBuilder<Map<String, dynamic>>(
            future: _modelEvaluation,
            builder: (context, snapshot) {
              if (snapshot.hasError) {
                return ListTile(
                  title: Text(L.t('admin_load_fail')),
                  trailing: IconButton(
                    tooltip: L.t('retry'),
                    onPressed: () => setState(
                        () => _modelEvaluation = _loadModelEvaluation()),
                    icon: const Icon(Icons.refresh),
                  ),
                );
              }
              if (!snapshot.hasData) {
                return const Padding(
                  padding: EdgeInsets.all(16),
                  child: LinearProgressIndicator(),
                );
              }

              final report = snapshot.data!;
              final performance = report['performance'] as Map<String, dynamic>;
              final enoughData = report['evaluation_status'] == 'preliminary';
              return Column(
                children: [
                  ListTile(
                    title: Text(L.t('model_evaluation_sample_count')),
                    subtitle: Text(
                      '${performance['sample_count']} • '
                      '${L.t(enoughData ? 'model_evaluation_preliminary' : 'model_evaluation_insufficient')}',
                    ),
                  ),
                  ListTile(
                    title: Text(
                      '${L.t('monitoring_accuracy')} / '
                      '${L.t('monitoring_precision')} / '
                      '${L.t('monitoring_recall')} / F1',
                    ),
                    subtitle: Text(
                      '${_monitoringPercent(performance['accuracy'])} / '
                      '${_monitoringPercent(performance['precision'])} / '
                      '${_monitoringPercent(performance['recall'])} / '
                      '${_monitoringPercent(performance['f1_score'])}',
                    ),
                  ),
                  ListTile(
                    title: Text(L.t('model_evaluation_threshold')),
                    subtitle: Text('≥ ${report['prediction_threshold']}'),
                  ),
                  Padding(
                    padding: const EdgeInsets.fromLTRB(16, 0, 16, 12),
                    child: Text(
                      L.t('model_evaluation_limitation'),
                      style: Theme.of(context).textTheme.bodySmall,
                    ),
                  ),
                ],
              );
            },
          ),
        ],
      ),
    );
  }

  Widget _buildDataRetentionPolicy() {
    return Card(
      child: ExpansionTile(
        leading: const Icon(Icons.policy_outlined),
        title: Text(L.t('retention_title')),
        subtitle: Text(L.t('retention_subtitle')),
        children: [
          FutureBuilder<Map<String, dynamic>>(
            future: _retentionPolicy,
            builder: (context, snapshot) {
              if (snapshot.hasError) {
                return ListTile(
                  title: Text(L.t('admin_load_fail')),
                  trailing: IconButton(
                    tooltip: L.t('retry'),
                    onPressed: () => setState(
                        () => _retentionPolicy = _loadRetentionPolicy()),
                    icon: const Icon(Icons.refresh),
                  ),
                );
              }
              if (!snapshot.hasData) {
                return const Padding(
                  padding: EdgeInsets.all(16),
                  child: LinearProgressIndicator(),
                );
              }

              final policy = snapshot.data!;
              return Column(
                children: [
                  ListTile(
                    title: Text(L.t('retention_evidence')),
                    trailing: Text(
                      '${policy['evidence_retention_days']} days',
                    ),
                  ),
                  ListTile(
                    title: Text(L.t('retention_transactions')),
                    trailing: Text(
                      '${policy['transaction_retention_days']} days',
                    ),
                  ),
                  ListTile(
                    title: Text(L.t('retention_audit_logs')),
                    trailing: Text(
                      '${policy['security_audit_retention_days']} days',
                    ),
                  ),
                  ListTile(
                    title: Text(L.t('retention_cleanup_interval')),
                    trailing: Text(
                      '${policy['cleanup_interval_hours']} hours',
                    ),
                  ),
                ],
              );
            },
          ),
        ],
      ),
    );
  }

  String _notificationDate(dynamic value) {
    final date = DateTime.tryParse(value?.toString() ?? '');
    return date == null
        ? ''
        : DateFormat.yMMMd().add_jm().format(date.toLocal());
  }

  Future<void> _reviewFeedback(Map<String, dynamic> item, String status) async {
    try {
      await BackendApi.instance.reviewTransactionFeedback(
        id: (item['id'] as num).toInt(),
        status: status,
      );
      if (mounted) setState(() => _feedback = _loadFeedback());
    } on ApiException catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(error.message)),
        );
      }
    }
  }

  Future<void> _updateEscalation(
      Map<String, dynamic> item, String status) async {
    try {
      await BackendApi.instance.updateIncidentEscalation(
        id: (item['id'] as num).toInt(),
        status: status,
      );
      if (mounted) {
        setState(() => _escalations = _loadEscalations());
      }
    } on ApiException catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(error.message)),
        );
      }
    }
  }

  Future<void> _setStatus(Map<String, dynamic> item, String status) async {
    try {
      await BackendApi.instance
          .updateAlert((item['id'] as num).toInt(), status);
      await _refresh();
    } on ApiException catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(error.message)),
        );
      }
    } catch (_) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text(L.t('alert_update_fail'))),
        );
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final isAdmin = AuthStore.instance.isAdmin;

    return FutureBuilder<List<Map<String, dynamic>>>(
      future: _history,
      builder: (context, snapshot) {
        if (snapshot.hasError) {
          return Center(
            child: Padding(
              padding: const EdgeInsets.all(24),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  const Icon(Icons.error_outline, size: 48, color: Colors.red),
                  const SizedBox(height: 16),
                  Text(
                    L.t('load_fail'),
                    style: theme.textTheme.titleMedium,
                  ),
                  Text('${L.t('error_prefix')}: ${snapshot.error}',
                      textAlign: TextAlign.center),
                  const SizedBox(height: 24),
                  FilledButton(onPressed: _refresh, child: Text(L.t('retry'))),
                ],
              ),
            ),
          );
        }
        if (!snapshot.hasData) {
          return const Center(child: CircularProgressIndicator());
        }

        final items = snapshot.data!;
        final types = <String, int>{};
        int highRiskCount = 0;

        for (final item in items) {
          final type = item['kind'] == 'receipt'
              ? L.t('receipt')
              : item['kind'] == 'sms'
                  ? 'SMS'
                  : L.t('transfer');
          types[type] = (types[type] ?? 0) + 1;
          if ((item['risk_score'] as num) >= 60) {
            highRiskCount++;
          }
        }

        return RefreshIndicator(
          onRefresh: _refresh,
          child: ListView(
            padding: const EdgeInsets.all(16),
            children: [
              Text(
                isAdmin ? L.t('admin_dash') : L.t('tab_dash'),
                style: theme.textTheme.headlineSmall
                    ?.copyWith(fontWeight: FontWeight.bold),
              ),
              const SizedBox(height: 16),
              Card(
                child: ExpansionTile(
                  leading: const Icon(Icons.notifications_active_outlined),
                  title: Text(L.t('notifications')),
                  children: [
                    FutureBuilder<List<Map<String, dynamic>>>(
                      future: _notifications,
                      builder: (context, notificationSnapshot) {
                        if (notificationSnapshot.hasError) {
                          return ListTile(
                            title: Text(L.t('admin_load_fail')),
                            trailing: IconButton(
                              tooltip: L.t('retry'),
                              onPressed: () => setState(
                                  () => _notifications = _loadNotifications()),
                              icon: const Icon(Icons.refresh),
                            ),
                          );
                        }
                        if (!notificationSnapshot.hasData) {
                          return const Padding(
                            padding: EdgeInsets.all(16),
                            child: LinearProgressIndicator(),
                          );
                        }
                        final notifications = notificationSnapshot.data!;
                        if (notifications.isEmpty) {
                          return ListTile(
                            title: Text(L.t('no_notifications')),
                          );
                        }
                        return Column(
                          children: [
                            for (final notification in notifications)
                              ListTile(
                                leading: Icon(
                                  notification['read_at'] == null
                                      ? Icons.mark_email_unread_outlined
                                      : Icons.mark_email_read_outlined,
                                ),
                                title: Text(L.t('notification_title')),
                                subtitle: Text(
                                  '${_notificationMessage(notification['kind'].toString())}\n'
                                  '#${notification['transaction_id']} • '
                                  '${_notificationDate(notification['created_at'])}',
                                ),
                                trailing: notification['read_at'] == null
                                    ? IconButton(
                                        tooltip: L.t('notification_mark_read'),
                                        onPressed: () => _markNotificationRead(
                                          (notification['id'] as num).toInt(),
                                        ),
                                        icon: const Icon(Icons.done),
                                      )
                                    : null,
                              ),
                          ],
                        );
                      },
                    ),
                  ],
                ),
              ),
              if (isAdmin) ...[
                _buildModelMonitoring(),
                _buildModelEvaluation(),
                _buildDataRetentionPolicy(),
              ],
              Card(
                child: ListTile(
                  leading: const Icon(Icons.privacy_tip_outlined),
                  title: Text(L.t('privacy_title')),
                  subtitle: Text(L.t('privacy_subtitle')),
                  trailing: const Icon(Icons.chevron_right),
                  onTap: () => Navigator.of(context).push(
                    MaterialPageRoute(
                      builder: (_) => const PrivacySettingsScreen(),
                    ),
                  ),
                ),
              ),
              if (isAdmin) ...[
                Row(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  children: [
                    Text(
                      L.t('users'),
                      style: theme.textTheme.titleMedium
                          ?.copyWith(fontWeight: FontWeight.bold),
                    ),
                    IconButton(
                      tooltip: L.t('refresh'),
                      onPressed: () => setState(() => _users = _loadUsers()),
                      icon: const Icon(Icons.refresh),
                    ),
                  ],
                ),
                FutureBuilder<List<Map<String, dynamic>>>(
                  future: _users,
                  builder: (context, userSnapshot) {
                    if (userSnapshot.hasError) {
                      return Card(
                        child: ListTile(
                          leading: const Icon(Icons.error_outline),
                          title: Text(L.t('admin_load_fail')),
                          trailing: IconButton(
                            tooltip: L.t('retry'),
                            onPressed: () =>
                                setState(() => _users = _loadUsers()),
                            icon: const Icon(Icons.refresh),
                          ),
                        ),
                      );
                    }
                    if (!userSnapshot.hasData) {
                      return const Card(
                        child: Padding(
                          padding: EdgeInsets.all(16),
                          child: LinearProgressIndicator(),
                        ),
                      );
                    }

                    final users = userSnapshot.data!;
                    if (users.isEmpty) {
                      return Card(
                        child: ListTile(
                          leading: const Icon(Icons.people_outline),
                          title: Text(L.t('no_users')),
                        ),
                      );
                    }
                    return Card(
                      child: Column(
                        children: [
                          for (final user in users)
                            ListTile(
                              leading: const CircleAvatar(
                                child: Icon(Icons.person),
                              ),
                              title: Text(
                                user['email']?.toString() ?? L.t('user_role'),
                              ),
                              subtitle: Text(
                                '${L.t('role')}: ${user['role'] == 'admin' ? L.t('admin_role') : L.t('user_role')}',
                              ),
                              trailing: Text(
                                _userCreatedDate(user['created_at']),
                                style: theme.textTheme.labelSmall,
                              ),
                            ),
                        ],
                      ),
                    );
                  },
                ),
                const SizedBox(height: 16),
              ],
              Card(
                child: ListTile(
                  leading: const Icon(Icons.compare_arrows),
                  title: Text(L.t('payment_reconciliation')),
                  subtitle: Text(
                    L.t('compare_expected_verified'),
                  ),
                  trailing: const Icon(Icons.chevron_right),
                  onTap: () => Navigator.of(context).push(
                    MaterialPageRoute(
                      builder: (_) => const ReconciliationScreen(),
                    ),
                  ),
                ),
              ),
              if (isAdmin)
                Card(
                  child: ExpansionTile(
                    title: const Text('Incident escalations'),
                    subtitle: const Text('Review and assign high-risk cases'),
                    children: [
                      FutureBuilder<List<Map<String, dynamic>>>(
                        future: _escalations,
                        builder: (context, escalationSnapshot) {
                          if (escalationSnapshot.hasError) {
                            return ListTile(
                              title: const Text('Could not load escalations'),
                              trailing: IconButton(
                                tooltip: L.t('retry'),
                                onPressed: () => setState(
                                    () => _escalations = _loadEscalations()),
                                icon: const Icon(Icons.refresh),
                              ),
                            );
                          }
                          if (!escalationSnapshot.hasData) {
                            return const Padding(
                              padding: EdgeInsets.all(16),
                              child: LinearProgressIndicator(),
                            );
                          }
                          final escalations = escalationSnapshot.data!;
                          if (escalations.isEmpty) {
                            return const ListTile(
                              title: Text('No escalated cases'),
                            );
                          }
                          return Column(
                            children: [
                              for (final escalation in escalations)
                                ListTile(
                                  title: Text(
                                    'Case #${escalation['transaction_id']} • ${escalation['priority']}',
                                  ),
                                  subtitle: Text(
                                    '${escalation['team']} • ${escalation['status']}\n${escalation['reason']}',
                                    maxLines: 3,
                                    overflow: TextOverflow.ellipsis,
                                  ),
                                  trailing: PopupMenuButton<String>(
                                    onSelected: (status) =>
                                        _updateEscalation(escalation, status),
                                    itemBuilder: (context) => const [
                                      PopupMenuItem(
                                        value: 'assigned',
                                        child: Text('Assign to me'),
                                      ),
                                      PopupMenuItem(
                                        value: 'investigating',
                                        child: Text('Investigating'),
                                      ),
                                      PopupMenuItem(
                                        value: 'resolved',
                                        child: Text('Resolve'),
                                      ),
                                      PopupMenuItem(
                                        value: 'rejected',
                                        child: Text('Reject'),
                                      ),
                                    ],
                                  ),
                                ),
                            ],
                          );
                        },
                      ),
                    ],
                  ),
                ),
              if (isAdmin)
                Card(
                  child: ExpansionTile(
                    title: const Text('Detection feedback'),
                    subtitle: const Text('Review reports of incorrect results'),
                    children: [
                      FutureBuilder<List<Map<String, dynamic>>>(
                        future: _feedback,
                        builder: (context, feedbackSnapshot) {
                          if (feedbackSnapshot.hasError) {
                            return ListTile(
                              title: const Text('Could not load feedback'),
                              trailing: IconButton(
                                tooltip: L.t('retry'),
                                onPressed: () =>
                                    setState(() => _feedback = _loadFeedback()),
                                icon: const Icon(Icons.refresh),
                              ),
                            );
                          }
                          if (!feedbackSnapshot.hasData) {
                            return const Padding(
                              padding: EdgeInsets.all(16),
                              child: LinearProgressIndicator(),
                            );
                          }
                          final feedbackItems = feedbackSnapshot.data!;
                          if (feedbackItems.isEmpty) {
                            return const ListTile(
                              title: Text('No pending feedback'),
                            );
                          }
                          return Column(
                            children: [
                              for (final feedback in feedbackItems)
                                ListTile(
                                  title: Text(
                                    'Transaction #${feedback['transaction_id']} • ${feedback['feedback_type']}',
                                  ),
                                  subtitle: Text(
                                    feedback['comment']?.toString() ??
                                        'No additional details',
                                  ),
                                  trailing: PopupMenuButton<String>(
                                    onSelected: (status) =>
                                        _reviewFeedback(feedback, status),
                                    itemBuilder: (context) => const [
                                      PopupMenuItem(
                                        value: 'accepted',
                                        child: Text('Accept'),
                                      ),
                                      PopupMenuItem(
                                        value: 'needs_info',
                                        child: Text('Needs information'),
                                      ),
                                      PopupMenuItem(
                                        value: 'rejected',
                                        child: Text('Reject'),
                                      ),
                                    ],
                                  ),
                                ),
                            ],
                          );
                        },
                      ),
                    ],
                  ),
                ),
              if (isAdmin)
                Card(
                  child: ExpansionTile(
                    title: Text(L.t('privacy_deletion_queue')),
                    subtitle: Text(L.t('privacy_deletion_queue_subtitle')),
                    children: [
                      FutureBuilder<List<Map<String, dynamic>>>(
                        future: _privacyRequests,
                        builder: (context, requestSnapshot) {
                          if (requestSnapshot.hasError) {
                            return ListTile(
                              title: Text(L.t('admin_load_fail')),
                              trailing: IconButton(
                                tooltip: L.t('retry'),
                                onPressed: () => setState(() =>
                                    _privacyRequests = _loadPrivacyRequests()),
                                icon: const Icon(Icons.refresh),
                              ),
                            );
                          }
                          if (!requestSnapshot.hasData) {
                            return const Padding(
                              padding: EdgeInsets.all(16),
                              child: LinearProgressIndicator(),
                            );
                          }
                          final requests = requestSnapshot.data!;
                          if (requests.isEmpty) {
                            return ListTile(
                              title: Text(L.t('privacy_no_requests')),
                            );
                          }
                          return Column(
                            children: [
                              for (final request in requests)
                                ListTile(
                                  title: Text(
                                    request['requested_by_email']?.toString() ??
                                        'Request #${request['id']}',
                                  ),
                                  subtitle: Text(
                                    '${request['status']} • '
                                    '${request['reason']?.toString() ?? L.t('delete_account')}',
                                  ),
                                  trailing: const {'pending', 'in_review'}
                                          .contains(request['status'])
                                      ? PopupMenuButton<String>(
                                          onSelected: (status) =>
                                              _reviewPrivacyRequest(
                                                  request, status),
                                          itemBuilder: (context) => [
                                            PopupMenuItem(
                                              value: 'in_review',
                                              child: Text(
                                                  L.t('privacy_mark_review')),
                                            ),
                                            PopupMenuItem(
                                              value: 'completed',
                                              child: Text(L.t(
                                                  'privacy_complete_deletion')),
                                            ),
                                            PopupMenuItem(
                                              value: 'rejected',
                                              child: Text(L
                                                  .t('privacy_reject_request')),
                                            ),
                                          ],
                                        )
                                      : null,
                                ),
                            ],
                          );
                        },
                      ),
                    ],
                  ),
                ),
              Card(
                child: ListTile(
                  leading: const Icon(Icons.history),
                  title: Text(L.t('fraud_check_history')),
                  subtitle: Text(
                    L.t('review_past_checks'),
                  ),
                  trailing: const Icon(Icons.chevron_right),
                  onTap: () => Navigator.of(context).push(
                    MaterialPageRoute(
                      builder: (_) => const TransactionHistoryScreen(),
                    ),
                  ),
                ),
              ),
              Card(
                child: ListTile(
                  leading: const Icon(Icons.offline_bolt_outlined),
                  title: Text(L.t('offline_safety_mode')),
                  subtitle: Text(
                    L.t('offline_safety_subtitle'),
                  ),
                  trailing: const Icon(Icons.chevron_right),
                  onTap: () => Navigator.of(context).push(
                    MaterialPageRoute(
                      builder: (_) => const OfflineSafetyScreen(),
                    ),
                  ),
                ),
              ),
              const SizedBox(height: 16),

              // Summary Cards
              Row(
                children: [
                  _SummaryCard(
                    label: L.t('total_checks'),
                    value: items.length.toString(),
                    icon: Icons.bar_chart,
                    color: theme.colorScheme.primary,
                  ),
                  const SizedBox(width: 12),
                  _SummaryCard(
                    label: L.t('high_risk'),
                    value: highRiskCount.toString(),
                    icon: Icons.warning_amber_rounded,
                    color: Colors.red,
                  ),
                ],
              ),
              const SizedBox(height: 24),

              Text(
                L.t('fraud_by_type'),
                style: theme.textTheme.titleMedium
                    ?.copyWith(fontWeight: FontWeight.bold),
              ),
              const SizedBox(height: 12),
              if (types.isEmpty)
                Text(L.t('no_transactions'))
              else
                Card(
                  child: Padding(
                    padding: const EdgeInsets.all(16),
                    child: Column(
                      children: [
                        for (final entry in types.entries) ...[
                          Row(
                            children: [
                              Text(entry.key,
                                  style: const TextStyle(
                                      fontWeight: FontWeight.w500)),
                              const Spacer(),
                              Text('${entry.value}',
                                  style: const TextStyle(
                                      fontWeight: FontWeight.bold)),
                            ],
                          ),
                          const SizedBox(height: 8),
                          LinearProgressIndicator(
                            value:
                                items.isEmpty ? 0 : entry.value / items.length,
                            minHeight: 8,
                            borderRadius: BorderRadius.circular(4),
                          ),
                          if (entry.key != types.keys.last)
                            const SizedBox(height: 16),
                        ],
                      ],
                    ),
                  ),
                ),

              const SizedBox(height: 24),
              Row(
                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                children: [
                  Text(
                    L.t('alerts'),
                    style: theme.textTheme.titleMedium
                        ?.copyWith(fontWeight: FontWeight.bold),
                  ),
                  TextButton(onPressed: _refresh, child: Text(L.t('refresh'))),
                ],
              ),
              const SizedBox(height: 8),
              if (items.isEmpty)
                Padding(
                  padding: const EdgeInsets.symmetric(vertical: 40),
                  child: Center(
                    child: Text(
                      L.t('no_transactions'),
                      style: const TextStyle(
                          fontStyle: FontStyle.italic, color: Colors.grey),
                    ),
                  ),
                )
              else
                for (final item in items)
                  Card(
                    margin: const EdgeInsets.only(bottom: 12),
                    child: ListTile(
                      contentPadding: const EdgeInsets.symmetric(
                          horizontal: 16, vertical: 8),
                      leading: RiskFlag(
                        score: (item['risk_score'] as num).toInt(),
                      ),
                      title: Text(
                        '${item['kind'] == 'receipt' ? L.t('receipt') : L.t('transfer')} • #${item['id']}',
                        style: const TextStyle(fontWeight: FontWeight.bold),
                      ),
                      subtitle: Padding(
                        padding: const EdgeInsets.only(top: 4),
                        child: Text(
                          [
                            if (item['provider'] != null) item['provider'],
                            if (item['reference'] != null) item['reference'],
                            '${L.t('status')}: ${_reviewStatusLabel(item['review_status'] as String)}',
                          ].join(' • '),
                          style: theme.textTheme.bodySmall,
                        ),
                      ),
                      trailing: isAdmin
                          ? PopupMenuButton<String>(
                              icon: const Icon(Icons.more_vert),
                              onSelected: (s) => _setStatus(item, s),
                              itemBuilder: (context) => _statuses
                                  .map((s) => PopupMenuItem(
                                      value: s,
                                      child: Text(_reviewStatusLabel(s))))
                                  .toList(),
                            )
                          : const Icon(Icons.chevron_right, size: 16),
                    ),
                  ),
            ],
          ),
        );
      },
    );
  }

  String _userCreatedDate(dynamic value) {
    final date = DateTime.tryParse(value?.toString() ?? '');
    return date == null ? '' : DateFormat.yMMMd().format(date);
  }
}

class _SummaryCard extends StatelessWidget {
  final String label;
  final String value;
  final IconData icon;
  final Color color;

  const _SummaryCard({
    required this.label,
    required this.value,
    required this.icon,
    required this.color,
  });

  @override
  Widget build(BuildContext context) {
    return Expanded(
      child: Container(
        padding: const EdgeInsets.all(16),
        decoration: BoxDecoration(
          color: color.withValues(alpha: 0.05),
          borderRadius: BorderRadius.circular(20),
          border: Border.all(color: color.withValues(alpha: 0.1)),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Icon(icon, color: color, size: 24),
            const SizedBox(height: 12),
            Text(value,
                style:
                    const TextStyle(fontSize: 24, fontWeight: FontWeight.bold)),
            Text(label,
                style: TextStyle(color: Colors.grey.shade600, fontSize: 12)),
          ],
        ),
      ),
    );
  }
}
