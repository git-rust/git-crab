# frozen_string_literal: true

require 'json'
require 'rspec/core'
require 'set'

class GitCrabDeclarations
  RSpec::Core::Formatters.register self, :dump_summary

  def initialize(output)
    @output = output
  end

  def dump_summary(notification)
    raise 'expected discovery only' unless RSpec.configuration.dry_run?

    selected = notification.examples.map(&:id).to_set
    rows = RSpec.world.all_examples.map do |example|
      metadata = example.metadata
      selection = if !selected.include?(example.id)
                    'filtered'
                  elsif metadata[:skip]
                    'skipped'
                  elsif metadata[:pending] || example.execution_result.status == :pending
                    'pending'
                  else
                    'ready'
                  end
      included = metadata.fetch(:shared_group_inclusion_backtrace, []).map do |entry|
        entry.inclusion_location.split(':in ').first
      end
      {
        id: example.id, title: example.full_description, file: metadata[:file_path],
        line: metadata[:line_number], included: included, selection: selection,
        category: metadata[:feature_category], flags: metadata[:feature_flag],
        tags: metadata.select { |_, value| value.equal?(true) }.keys.sort
      }
    end
    @output.puts JSON.generate(rows.sort_by { |row| row[:id] })
  end
end
