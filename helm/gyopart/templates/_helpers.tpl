{{- define "gyopart.namespace" -}}
{{- .Values.namespace.name | default .Release.Namespace -}}
{{- end -}}

{{- define "gyopart.labels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: gyopart
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version | replace "+" "_" }}
{{- end -}}

{{/*
LAN hostnames' domains: .Values.domain, plus its home.arpa twin while the LAN moves off .local (RFC 6762 reserves
.local for mDNS, so phones and Tailscale clients won't resolve it): gyopart.local -> also gyopart.home.arpa.
Space-separated; split with splitList.
*/}}
{{- define "gyopart.lanDomains" -}}
{{ .Values.domain }}{{ if hasSuffix ".local" .Values.domain }} {{ trimSuffix ".local" .Values.domain }}.home.arpa{{ end }}
{{- end }}
