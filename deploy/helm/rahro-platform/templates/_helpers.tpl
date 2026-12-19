{{- define "rahro.labels" -}}
app.kubernetes.io/part-of: rahro
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}

{{- define "rahro.probe" -}}
httpGet:
  path: {{ .path }}
  port: {{ .port }}
periodSeconds: {{ .period | default 5 }}
timeoutSeconds: 2
failureThreshold: {{ .failures | default 3 }}
{{- end }}
