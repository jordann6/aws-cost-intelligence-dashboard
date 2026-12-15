variable "region" {
  type    = string
  default = "us-east-1"
}

variable "alert_email" {
  description = "Anomaly alert address; empty disables the subscription"
  type        = string
  default     = ""
}

variable "reserved_concurrency" {
  description = "Reserved concurrent executions per function (ingester, analyzer, api). Empty leaves them unreserved, which a new account needs because its Lambda limit of 10 must stay fully unreserved. Set after the limit is raised."
  type        = map(number)
  default     = {}
}

variable "required_tags" {
  type    = list(string)
  default = ["Environment", "Project", "ManagedBy", "CostCenter"]
}

variable "workload_tag" {
  description = "The one workload tag the LZ enforces and the dashboard breaks spend down by"
  type        = string
  default     = "Project"
}

variable "runtime_boundary_arn" {
  description = "Permissions boundary every role here must carry (output dashboard_runtime_boundary_arn of aws-landing-zone/finops)"
  type        = string

  validation {
    condition     = can(regex("^arn:aws:iam::[0-9]{12}:policy/lz-cost-dashboard-runtime-boundary$", var.runtime_boundary_arn))
    error_message = "Expected the finops account's lz-cost-dashboard-runtime-boundary policy ARN."
  }
}

variable "athena_workgroup" {
  type    = string
  default = "finops"
}

variable "glue_database" {
  type    = string
  default = "finops"
}

variable "cur_table" {
  type    = string
  default = "cur2"
}

variable "cur_bucket" {
  description = "CUR 2.0 bucket; the tag compliance report is written under reports/"
  type        = string
  default     = "lz-finops-cur-499598415530"
}

variable "athena_results_bucket" {
  type    = string
  default = "lz-finops-athena-results-499598415530"
}

variable "frontend_origin" {
  description = "CORS origin for the API; the CloudFront domain once known, else *"
  type        = string
  default     = "*"
}

variable "min_anomaly_usd" {
  description = "Minimum daily cost in USD before the analyzer reports a z-score anomaly."
  type        = number
  default     = 1
  validation {
    condition     = var.min_anomaly_usd >= 0
    error_message = "The floor cannot be negative."
  }
}
