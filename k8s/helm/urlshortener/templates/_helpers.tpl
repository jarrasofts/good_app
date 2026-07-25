{{/*
Template helpers.

Everything reused across more than one manifest lives here. The naming
conventions follow the Helm community standard (`chart.name`, `chart.fullname`,
`chart.labels`) so the chart behaves the way anyone reading it expects.
*/}}

{{/* Chart name, overridable. */}}
{{- define "urlshortener.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Fully-qualified app name.

Truncated to 63 characters because that is the Kubernetes limit for a DNS label,
and a name that exceeds it is rejected at apply time -- usually only in the one
environment whose release name happens to be long.
*/}}
{{- define "urlshortener.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "urlshortener.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels applied to every object.

`app.kubernetes.io/*` are the standard recommended labels; tooling (kubectl,
Lens, Datadog, the Prometheus Operator) keys off them, so using anything else
means losing that integration for free.
*/}}
{{- define "urlshortener.labels" -}}
helm.sh/chart: {{ include "urlshortener.chart" . }}
{{ include "urlshortener.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: urlshortener
environment: {{ .Values.environment }}
{{- end }}

{{/*
Selector labels.

CRITICAL: a Deployment's `spec.selector` is IMMUTABLE. Anything that can change
between releases (the version, the chart version, a checksum) must stay out of
these, or the next `helm upgrade` fails with "field is immutable" and the only
fix is deleting the Deployment.
*/}}
{{- define "urlshortener.selectorLabels" -}}
app.kubernetes.io/name: {{ include "urlshortener.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "urlshortener.backend.selectorLabels" -}}
{{ include "urlshortener.selectorLabels" . }}
app.kubernetes.io/component: backend
{{- end }}

{{- define "urlshortener.worker.selectorLabels" -}}
{{ include "urlshortener.selectorLabels" . }}
app.kubernetes.io/component: worker
{{- end }}

{{- define "urlshortener.frontend.selectorLabels" -}}
{{ include "urlshortener.selectorLabels" . }}
app.kubernetes.io/component: frontend
{{- end }}

{{- define "urlshortener.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "urlshortener.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/* Image references ------------------------------------------------------ */}}

{{- define "urlshortener.backend.image" -}}
{{- $tag := default .Values.global.imageTag .Values.backend.image.tag -}}
{{- printf "%s/%s-%s:%s" .Values.global.imageRegistry .Values.global.imageRepository .Values.backend.image.repository $tag -}}
{{- end }}

{{- define "urlshortener.worker.image" -}}
{{- $tag := default .Values.global.imageTag .Values.worker.image.tag -}}
{{- printf "%s/%s-%s:%s" .Values.global.imageRegistry .Values.global.imageRepository .Values.worker.image.repository $tag -}}
{{- end }}

{{- define "urlshortener.frontend.image" -}}
{{- $tag := default .Values.global.imageTag .Values.frontend.image.tag -}}
{{- printf "%s/%s-%s:%s" .Values.global.imageRegistry .Values.global.imageRepository .Values.frontend.image.repository $tag -}}
{{- end }}

{{/* Secret name ----------------------------------------------------------- */}}
{{- define "urlshortener.secretName" -}}
{{- if .Values.secrets.existingSecret }}
{{- .Values.secrets.existingSecret }}
{{- else }}
{{- printf "%s-secrets" (include "urlshortener.fullname" .) }}
{{- end }}
{{- end }}

{{- define "urlshortener.configMapName" -}}
{{- printf "%s-config" (include "urlshortener.fullname" .) }}
{{- end }}

{{/* Dependency hostnames -------------------------------------------------- */}}

{{- define "urlshortener.postgresql.host" -}}
{{- if .Values.postgresql.enabled }}
{{- printf "%s-postgresql" (include "urlshortener.fullname" .) }}
{{- else }}
{{- required "postgresql.external.host is required when postgresql.enabled is false" .Values.postgresql.external.host }}
{{- end }}
{{- end }}

{{- define "urlshortener.redis.host" -}}
{{- if .Values.redis.enabled }}
{{- printf "%s-redis" (include "urlshortener.fullname" .) }}
{{- else }}
{{- required "redis.external.host is required when redis.enabled is false" .Values.redis.external.host }}
{{- end }}
{{- end }}

{{/*
Environment block shared by the API, the worker and the migration Job.

Defined once so the three can never drift. Secret values arrive via
`secretKeyRef` -- never as literal env values, which would put them in
`kubectl describe pod` output for anyone with read access.
*/}}
{{- define "urlshortener.commonEnv" -}}
- name: ENVIRONMENT
  valueFrom:
    configMapKeyRef:
      name: {{ include "urlshortener.configMapName" . }}
      key: ENVIRONMENT
- name: LOG_LEVEL
  valueFrom:
    configMapKeyRef:
      name: {{ include "urlshortener.configMapName" . }}
      key: LOG_LEVEL
- name: DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "urlshortener.secretName" . }}
      key: DATABASE_URL
- name: REDIS_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "urlshortener.secretName" . }}
      key: REDIS_URL
- name: CELERY_BROKER_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "urlshortener.secretName" . }}
      key: CELERY_BROKER_URL
- name: CELERY_RESULT_BACKEND
  valueFrom:
    secretKeyRef:
      name: {{ include "urlshortener.secretName" . }}
      key: CELERY_RESULT_BACKEND
- name: ADMIN_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "urlshortener.secretName" . }}
      key: ADMIN_API_KEY
- name: IP_HASH_SALT
  valueFrom:
    secretKeyRef:
      name: {{ include "urlshortener.secretName" . }}
      key: IP_HASH_SALT
{{- end }}

{{/*
The Downward API block.

Exposing the pod name and node makes every log line and every span attributable
to a specific pod, which is the difference between "the service is slow" and
"this one pod on this one node is slow".
*/}}
{{- define "urlshortener.downwardApiEnv" -}}
- name: POD_NAME
  valueFrom:
    fieldRef:
      fieldPath: metadata.name
- name: POD_NAMESPACE
  valueFrom:
    fieldRef:
      fieldPath: metadata.namespace
- name: NODE_NAME
  valueFrom:
    fieldRef:
      fieldPath: spec.nodeName
- name: POD_IP
  valueFrom:
    fieldRef:
      fieldPath: status.podIP
{{- end }}

{{/*
Writable tmpfs volumes.

`readOnlyRootFilesystem: true` is a strong containment control, but Python needs
somewhere to write: /tmp, and the Prometheus multiprocess directory if it is
ever enabled. `emptyDir: medium: Memory` gives that without a writable disk.
*/}}
{{- define "urlshortener.tmpVolumes" -}}
- name: tmp
  emptyDir:
    medium: Memory
    sizeLimit: 64Mi
{{- end }}

{{- define "urlshortener.tmpVolumeMounts" -}}
- name: tmp
  mountPath: /tmp
{{- end }}
