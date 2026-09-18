import React from 'react'

// Unit economics: cost per thing, not cost per calendar day. Rolls the last 30
// days of per-provider records into a blended cost-per-inference, cost-per-1k-
// tokens, and cache hit rate. This is the metric that scales with the business.
export default function UnitEconomics({ data }) {
  if (!data || !data.length) return <p style={empty}>No unit economics yet. Runs once LLM traffic is logged.</p>

  const agg = {}
  for (const r of data) {
    const key = r.service || 'unknown'
    const a = agg[key] || (agg[key] = { cost: 0, requests: 0, tokens: 0, cached: 0 })
    a.cost += Number(r.cost || 0)
    a.requests += Number(r.requests || 0)
    a.tokens += Number(r.total_tokens || 0)
    // cache_hit_rate is a per-day ratio; weight it back by that day's requests.
    a.cached += Number(r.cache_hit_rate || 0) * Number(r.requests || 0)
  }

  const rows = Object.entries(agg)
    .map(([service, a]) => ({
      service,
      perInference: a.requests ? a.cost / a.requests : 0,
      per1k: a.tokens ? a.cost / (a.tokens / 1000) : 0,
      cacheRate: a.requests ? a.cached / a.requests : 0,
      requests: a.requests,
    }))
    .sort((x, y) => y.requests - x.requests)

  return (
    <table style={table}>
      <thead>
        <tr>{['Provider', '$/inference', '$/1k tokens', 'Cache hit', 'Requests'].map(h => <th key={h} style={th}>{h}</th>)}</tr>
      </thead>
      <tbody>
        {rows.map(r => (
          <tr key={r.service}>
            <td style={{ ...td, color: '#bbb' }}>{r.service.replace('LLM/', '')}</td>
            <td style={mono}>${r.perInference.toFixed(6)}</td>
            <td style={mono}>${r.per1k.toFixed(4)}</td>
            <td style={{ ...mono, color: r.cacheRate > 0 ? '#22c55e' : '#666' }}>{(r.cacheRate * 100).toFixed(1)}%</td>
            <td style={mono}>{r.requests.toLocaleString()}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

const table = { width: '100%', borderCollapse: 'collapse', fontSize: '12px' }
const th = { textAlign: 'left', padding: '5px 8px', color: '#444', fontWeight: 500, borderBottom: '1px solid #1c1c1c' }
const td = { padding: '5px 8px', borderBottom: '1px solid #181818', color: '#bbb' }
const mono = { ...td, fontFamily: 'monospace' }
const empty = { color: '#444', fontSize: '13px' }
