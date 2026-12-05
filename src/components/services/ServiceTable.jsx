import { Link, useNavigate } from 'react-router-dom';
import { Badge, DataTable } from '../common/ui';
import { fmtClock, fmtMem, ms, pct } from '../../utils/format';

export default function ServiceTable({ services }) {
  const nav = useNavigate();
  const order = { Critical: 2, Warning: 1, Normal: 0, Healthy: 0 };
  const columns = [
    { key: 'name', label: 'Service', sortable: true, render: (s) => <Link className="font-medium text-cyan-300 hover:underline" to={`/services/${s.id}`} onClick={(e) => e.stopPropagation()}>{s.name}</Link> },
    { key: 'level', label: 'Level', sortable: true, sortValue: (s) => order[s.level || s.status] ?? 0, render: (s) => <Badge value={s.level || (s.status === 'Healthy' ? 'Normal' : s.status)} /> },
    { key: 'cpu', label: 'CPU (%)', sortable: true, render: (s) => pct(s.cpu) },
    { key: 'memory', label: 'Memory', sortable: true, render: (s) => fmtMem(s.memory) },
    { key: 'latency', label: 'P95 (ms)', sortable: true, render: (s) => ms(s.latency) },
    { key: 'errorRate', label: 'Error rate (%)', sortable: true, render: (s) => (s.errorRate == null ? 'n/a' : pct(s.errorRate)) },
    { key: 'sigmaScore', label: 'Sigma', sortable: true, render: (s) => (s.sigmaScore == null ? '0.0σ' : `${Number(s.sigmaScore).toFixed(1)}σ`) },
    { key: 'risk', label: 'Risk', sortable: true, render: (s) => <span className={s.risk && s.risk !== 'stable' ? 'text-amber-300 font-medium' : 'text-slate-400'}>{s.risk || 'stable'}</span> },
    { key: 'updatedAt', label: 'Updated', sortable: true, render: (s) => fmtClock(s.updatedAt) },
  ];
  return <DataTable columns={columns} rows={services} rowKey="id" onRowClick={(s) => nav(`/services/${s.id}`)} empty="No services match your filters." />;
}
