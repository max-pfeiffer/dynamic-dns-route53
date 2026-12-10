{{/* Chart name */}}
{{- define "ddns.name" -}}
{{- .Chart.Name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Fully qualified app name */}}
{{- define "ddns.fullname" -}}
{{- if contains .Chart.Name .Release.Name }}
{{- .Release.Name | trunc 52 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 52 | trimSuffix "-" }}
{{- end }}
{{- end }}

{{/* Common labels */}}
{{- define "ddns.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{ include "ddns.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/* Labels identifying the pods */}}
{{- define "ddns.selectorLabels" -}}
app.kubernetes.io/name: {{ include "ddns.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/* Image reference: repository@digest if a digest is set, else repository:tag */}}
{{- define "ddns.image" -}}
{{- if .Values.image.digest }}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest }}
{{- else }}
{{- printf "%s:%s" .Values.image.repository (.Values.image.tag | default .Chart.AppVersion) }}
{{- end }}
{{- end }}

{{/* Normalised DNS name: lowercase, without trailing dot */}}
{{- define "ddns.normalise" -}}
{{- . | lower | trimSuffix "." }}
{{- end }}

{{/*
Cross-field checks that values.schema.json cannot express. Included from configmap.yaml, so it
runs on every render (helm lint / template / install and the Argo CD / Flux sync). The application
validates everything again at runtime.
*/}}
{{- define "ddns.validate" -}}
{{- $errors := list }}
{{- $dns := .Values.dns }}
{{- $domain := include "ddns.normalise" $dns.domain }}
{{- $seen := dict }}
{{- $typesByName := dict }}
{{- $delegations := list }}

{{- range $dns.records }}
  {{- $name := include "ddns.normalise" .name }}
  {{- $label := printf "%s/%s" $name .type }}
  {{- if not (or (eq $name $domain) (hasSuffix (printf ".%s" $domain) $name)) }}
    {{- $errors = append $errors (printf "%s: the name is not inside the domain %s" $label $domain) }}
  {{- end }}
  {{- if hasKey $seen $label }}
    {{- $errors = append $errors (printf "%s: duplicate record, name and type must be unique" $label) }}
  {{- end }}
  {{- $_ := set $seen $label true }}
  {{- $_ := set $typesByName $name (append (default (list) (get $typesByName $name)) .type) }}
  {{- if eq .type "NS" }}
    {{- if eq $name $domain }}
      {{- $errors = append $errors (printf "%s: NS records at the zone apex are managed by Route53" $label) }}
    {{- else }}
      {{- $servers := list }}
      {{- range .values }}
        {{- $servers = append $servers (include "ddns.normalise" .) }}
      {{- end }}
      {{- if has $name $servers }}
        {{- $errors = append $errors (printf "%s: a nameserver of the delegation must not have the delegated name itself, use a name below it, e.g. ns1.%s" $label $name) }}
      {{- end }}
      {{- $delegations = append $delegations (dict "name" $name "servers" $servers) }}
    {{- end }}
  {{- end }}
{{- end }}

{{- range $name, $types := $typesByName }}
  {{- if has "CNAME" $types }}
    {{- if eq $name $domain }}
      {{- $errors = append $errors (printf "%s/CNAME: a CNAME is not allowed at the zone apex" $name) }}
    {{- end }}
    {{- if gt (len $types) 1 }}
      {{- $errors = append $errors (printf "%s/CNAME: no other record may have the same name as a CNAME (found %s)" $name (without $types "CNAME" | uniq | sortAlpha | join ", ")) }}
    {{- end }}
  {{- end }}
{{- end }}

{{- range $delegation := $delegations }}
  {{- range $dns.records }}
    {{- $name := include "ddns.normalise" .name }}
    {{- $isTheDelegation := and (eq .type "NS") (eq $name $delegation.name) }}
    {{- $isBelow := or (eq $name $delegation.name) (hasSuffix (printf ".%s" $delegation.name) $name) }}
    {{- $isGlue := and (has .type (list "A" "AAAA")) (has $name $delegation.servers) }}
    {{- if and $isBelow (not $isTheDelegation) (not $isGlue) }}
      {{- $errors = append $errors (printf "%s/%s: the record is at or below the delegation %s/NS and would be hidden by it (only glue A/AAAA records of its own nameservers are allowed)" $name .type $delegation.name) }}
    {{- end }}
  {{- end }}
{{- end }}

{{- /* activeDeadlineSeconds limits the whole Job, so every attempt (1 + backoffLimit) must fit */}}
{{- $perAttempt := add (mul (int .Values.httpTimeout) 2) (int .Values.changeTimeout) 60 }}
{{- $attempts := add (int .Values.job.backoffLimit) 1 }}
{{- $minDeadline := mul $attempts $perAttempt }}
{{- if le (int .Values.job.activeDeadlineSeconds) $minDeadline }}
  {{- $errors = append $errors (printf "job.activeDeadlineSeconds (%d) must be larger than (job.backoffLimit + 1) x (httpTimeout x 2 + changeTimeout + 60) = %d x %d = %d, it limits all attempts of a Job together" (int .Values.job.activeDeadlineSeconds) $attempts $perAttempt $minDeadline) }}
{{- end }}

{{- if $errors }}
  {{- fail (printf "\n\ninvalid values (%d error(s)):\n  - %s\n" (len $errors) (join "\n  - " $errors)) }}
{{- end }}
{{- end }}
