{{- /* Backups (`backup.*`). One barman object-store configuration, rendered either in the
       Cluster (`backup.method: barmanObjectStore`, CNPG's in-tree backup, removed in CNPG
       1.32) or in an ObjectStore for the Barman Cloud Plugin (`backup.method: plugin`, which
       needs the plugin installed beside an operator >= 1.30). The bucket layout is the same:
       a cluster moved from one to the other keeps its destinationPath and its backups. */}}

{{- define "postgres-db.backupMethod" -}}
{{- $m := .Values.backup.method | default "barmanObjectStore" -}}
{{- if not (has $m (list "barmanObjectStore" "plugin")) -}}
{{- fail (printf "backup.method %q: barmanObjectStore or plugin" $m) -}}
{{- end -}}
{{- $m -}}
{{- end -}}

{{- /* The ObjectStore's name, method plugin: backup.objectStoreName, or the cluster's. */}}
{{- define "postgres-db.objectStoreName" -}}
{{- .Values.backup.objectStoreName | default .Values.cluster.name -}}
{{- end -}}

{{- /* True when the GCS key is given: as JSON (the chart makes Secret cnpg-backup-gcs) or as a
       Secret already in the namespace (backup.gcs.existingSecret). */}}
{{- define "postgres-db.backupGcs" -}}
{{- if or .Values.backup.gcs.applicationCredentials .Values.backup.gcs.existingSecret }}true{{ end -}}
{{- end -}}

{{- define "postgres-db.barmanConfiguration" -}}
destinationPath: {{ .Values.backup.destinationPath | quote }}
{{- if include "postgres-db.backupGcs" . }}
googleCredentials:
  applicationCredentials:
    {{- if .Values.backup.gcs.existingSecret }}
    name: {{ .Values.backup.gcs.existingSecret }}
    key: {{ .Values.backup.gcs.existingSecretKey | default "gcs.json" }}
    {{- else }}
    name: cnpg-backup-gcs
    key: credentials.json
    {{- end }}
{{- else }}
{{- if .Values.backup.s3.endpointURL }}
endpointURL: {{ .Values.backup.s3.endpointURL | quote }}
{{- end }}
s3Credentials:
  accessKeyId:
    name: cnpg-backup-s3
    key: S3_ACCESS_KEY_ID
  secretAccessKey:
    name: cnpg-backup-s3
    key: S3_SECRET_ACCESS_KEY
{{- end }}
wal:
  compression: {{ .Values.backup.compression }}
data:
  compression: {{ .Values.backup.compression }}
{{- end -}}

{{- /* barman's S3 client: checksums only where the store requires them (backup.s3.checksums). */}}
{{- define "postgres-db.backupEnv" -}}
{{- with (and .Values.backup.enabled .Values.backup.s3.checksums) -}}
- name: AWS_REQUEST_CHECKSUM_CALCULATION
  value: {{ . | quote }}
- name: AWS_RESPONSE_CHECKSUM_VALIDATION
  value: {{ . | quote }}
{{- end -}}
{{- end -}}
