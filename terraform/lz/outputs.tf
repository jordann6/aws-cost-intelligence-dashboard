output "api_url" {
  value = aws_apigatewayv2_api.dashboard.api_endpoint
}

output "table_name" {
  value = aws_dynamodb_table.dashboard.name
}

output "ingester_function" {
  value = aws_lambda_function.ingester.function_name
}

output "analyzer_function" {
  value = aws_lambda_function.analyzer.function_name
}
