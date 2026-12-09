{{- define "nv.check" -}}
{{- if not .Values.namespaces }}{{ fail "set namespaces, e.g. --set namespaces={shop}" }}{{ end -}}
{{- if has .Release.Namespace .Values.namespaces }}{{ fail "the agent must not manage its own namespace" }}{{ end -}}
{{- if not (has .Values.mode (list "observe" "approve" "auto")) }}{{ fail "mode must be observe, approve or auto" }}{{ end -}}
{{- end -}}
{{- define "nv.pod" -}}
securityContext: {runAsNonRoot: true, runAsUser: 65532, fsGroup: 65532, seccompProfile: {type: RuntimeDefault}}
{{- end -}}
{{- define "nv.ctr" -}}
securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
{{- end -}}
